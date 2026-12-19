"""
Help desk for unknown numbers (prospective clients and anyone else who isn't a carer,
a site or Paul). Kept fully separate from the carer help desk (helpdesk.py): its own
answer bank and log, and no access to any other Supabase data. An unknown number never
gets an answer from the carer answer bank.

Unknown number -> Klarra:
  1. First ever text: the redirect reply (email care@ / klarra@). Nothing goes to Paul.
  2. Any later text: she drafts a reply from the public answer bank (public_kb) and the
     conversation so far.
       draft   - 9pm to 5am Melbourne: sent straight away, listed in Paul's 5am email.
                 Daytime: the sender gets "Just a sec, working on this." and Paul gets
                 "P12 0412 345 678 said: ... I'd reply: ...".
       unknown - holding text; Paul gets a text and an email with the day's thread.
       ack     - bare "ok"/"thanks": no reply.

Paul -> Klarra (text, or reply to the email):
  "P12 yes"       send the draft
  "P12 no"        she asks him for the right answer
  "P12 <answer>"  she learns it (public_kb), rewrites it as an SMS and texts them

Tables: public_kb, public_questions, public_messages.
"""

import os
import re
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import db
import helpdesk

logger = logging.getLogger("knightingale-public-helpdesk")

MELB = ZoneInfo("Australia/Melbourne")
HOLDING_REPLY = helpdesk.HOLDING_REPLY
FIRST_REPLY = (
    "Hi, thanks for texting me. For care enquiries please email "
    "care@knightingale.com.au or klarra@knightingale.com.au."
)
TOP_K = 3
FALLBACK_KB_ROWS = 40
HISTORY_MESSAGES = 10
ANSWER_PATTERN = re.compile(r"^\s*p\s*(\d+)\b[\s:.\-]*(.*)$", re.IGNORECASE | re.DOTALL)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _overnight() -> bool:
    hour = datetime.now(timezone.utc).astimezone(MELB).hour
    return hour >= 21 or hour < 5


def _label(phone: str) -> str:
    p = db.normalise_phone(phone) or phone or ""
    if p.startswith("+61") and len(p) == 12:
        d = "0" + p[3:]
        return f"{d[:4]} {d[4:7]} {d[7:]}"
    return p


# --- storage -------------------------------------------------------------------

def _log(phone: str, direction: str, body: str, source: str | None = None,
         question_id: int | None = None) -> None:
    try:
        db.get_client().table("public_messages").insert({
            "phone": db.normalise_phone(phone), "direction": direction, "body": body,
            "source": source, "question_id": question_id,
        }).execute()
    except Exception:
        logger.exception("Failed to log public message")


def _seen_before(phone: str) -> bool:
    r = (db.get_client().table("public_messages").select("id")
         .eq("phone", db.normalise_phone(phone)).limit(1).execute())
    return bool(r.data)


def _history(phone: str) -> str:
    try:
        rows = (db.get_client().table("public_messages").select("direction, body")
                .eq("phone", db.normalise_phone(phone))
                .order("created_at", desc=True).limit(HISTORY_MESSAGES).execute().data or [])
    except Exception:
        logger.exception("Failed to load public history")
        return ""
    return "\n".join(f"{'Them' if r['direction'] == 'in' else 'Klarra'}: {r['body']}"
                     for r in reversed(rows))


def _embed(text: str) -> list[float] | None:
    try:
        return db.embed_situation(text)
    except Exception:
        logger.exception("Public help desk embedding failed")
        return None


def _candidates(text: str) -> list[dict]:
    client = db.get_client()
    try:
        rows = (client.table("public_kb").select("id, question, answer")
                .is_("embedding", "null").eq("active", True).limit(50).execute().data or [])
        for r in rows:
            emb = _embed(f"{r['question']}\n{r['answer']}")
            if emb is None:
                break
            client.table("public_kb").update({"embedding": emb}).eq("id", r["id"]).execute()
    except Exception:
        logger.exception("Public KB embedding backfill failed")
    emb = _embed(text)
    if emb is not None:
        try:
            return client.rpc("match_public_kb", {"p_embedding": emb, "p_limit": TOP_K}).execute().data or []
        except Exception:
            logger.exception("match_public_kb failed, using fallback list")
    return (client.table("public_kb").select("id, question, answer").eq("active", True)
            .order("created_at", desc=True).limit(FALLBACK_KB_ROWS).execute().data or [])


def _save_kb(question: str, answer: str, source: str, question_id: int | None = None,
             replace_id: int | None = None) -> int | None:
    client = db.get_client()
    payload = {"question": question.strip(), "answer": helpdesk._clean(answer),
               "embedding": _embed(f"{question}\n{answer}")}
    try:
        if replace_id:
            client.table("public_kb").update(payload).eq("id", replace_id).execute()
            return replace_id
        return client.table("public_kb").insert({
            **payload, "source": source, "source_question_id": question_id,
        }).execute().data[0]["id"]
    except Exception:
        logger.exception("Failed to save public answer")
        return None


def _bump_kb(kb_id: int | None, field: str) -> None:
    if not kb_id:
        return
    try:
        client = db.get_client()
        r = client.table("public_kb").select(field).eq("id", kb_id).limit(1).execute()
        if r.data:
            client.table("public_kb").update(
                {field: (r.data[0].get(field) or 0) + 1}).eq("id", kb_id).execute()
    except Exception:
        logger.exception("Failed to update public_kb %s", field)


def _send(q: dict, text: str, source: str) -> bool:
    try:
        db.send_sms(q["phone"], text)
    except Exception:
        logger.exception("Failed to text P%s", q.get("id"))
        return False
    _log(q["phone"], "out", text, source=source, question_id=q.get("id"))
    return True


# --- incoming text -----------------------------------------------------------------

TRIAGE_SYSTEM = (
    "You are Klarra, the SMS assistant for Knightingale, a Melbourne aged care and NDIS "
    "care and nursing agency run by Paul. Someone who is NOT a Knightingale carer or "
    "client site has texted (often a prospective client or family member). You get the "
    "conversation so far and a few saved answers Paul has taught you for the public. "
    "Decide kind:\n"
    "  draft = the saved answers or the conversation give you what you need. Write the "
    "reply using ONLY what they say. Never guess or add facts, prices or promises.\n"
    "  unknown = you don't have what you need. If in doubt, choose unknown.\n"
    "  ack = a bare acknowledgement with nothing to answer (ok, thanks).\n"
    "used_kb_id: the [number] of the saved answer you relied on, or null.\n"
    "Replies are SMS: warm, plain, brief (under 300 characters), Australian English, no "
    "markdown, no em dashes. Never share anything about carers, clients or participants. "
    "Never say or imply you checked with Paul; just give the answer.\n"
    'Respond ONLY with JSON: {"kind":"draft|unknown|ack","used_kb_id":number|null,"reply":"text or empty"}'
)


def handle_text(phone: str, body: str) -> None:
    """Background handling of a repeat text from an unknown number."""
    who = _label(phone)
    history = _history(phone)
    _log(phone, "in", body)
    candidates = _candidates(body)
    kb_text = "\n\n".join(f"[{c['id']}] Q: {c['question']}\nA: {c['answer']}"
                          for c in candidates) or "(no saved answers yet)"
    try:
        decision = helpdesk._json(helpdesk._claude(
            TRIAGE_SYSTEM,
            f"Conversation so far:\n{history or '(none)'}\n\nSaved answers:\n{kb_text}\n\n"
            f"Their new text: \"{body}\"",
            max_tokens=500,
        ))
    except Exception:
        logger.exception("Public triage failed, escalating")
        decision = {}

    kind = (decision.get("kind") or "unknown").lower()
    draft = helpdesk._clean(decision.get("reply"))
    used = decision.get("used_kb_id")
    used = used if isinstance(used, int) and any(c.get("id") == used for c in candidates) else None
    client = db.get_client()
    row = {"phone": db.normalise_phone(phone), "question": body}

    if kind == "ack":
        client.table("public_questions").insert({**row, "status": "ack", "answered_at": _now()}).execute()
        return

    if kind == "draft" and draft and _overnight():
        q = client.table("public_questions").insert({
            **row, "status": "auto_sent", "draft_reply": draft, "reply_sent": draft,
            "kb_id": used, "answered_at": _now(), "fyi_pending": True,
        }).execute().data[0]
        _log(phone, "out", HOLDING_REPLY, source="holding", question_id=q["id"])
        if _send(q, draft, "auto"):
            return
        client.table("public_questions").update({
            "status": "draft", "reply_sent": None, "answered_at": None, "fyi_pending": False,
        }).eq("id", q["id"]).execute()
        helpdesk._text_paul(f"P{q['id']} {who} said:\n{body}\n\nI'd reply:\n{draft}\n\n"
                            f"Reply P{q['id']} yes, or P{q['id']} + the right answer.")
        return

    if kind == "draft" and draft:
        q = client.table("public_questions").insert({
            **row, "status": "draft", "draft_reply": draft, "kb_id": used,
        }).execute().data[0]
        _log(phone, "out", HOLDING_REPLY, source="holding", question_id=q["id"])
        helpdesk._text_paul(f"P{q['id']} {who} (unknown number) said:\n{body}\n\nI'd reply:\n{draft}\n\n"
                            f"Reply P{q['id']} yes, or P{q['id']} + the right answer.")
        return

    q = client.table("public_questions").insert({**row, "status": "pending"}).execute().data[0]
    _log(phone, "out", HOLDING_REPLY, source="holding", question_id=q["id"])
    # Paul gets both: a text, plus an email with the day's thread.
    helpdesk._text_paul(f"P{q['id']} from {who} (unknown number):\n{body}\n\n"
                        f"Reply P{q['id']} + your answer.")
    _email_question(q, who)


def start_text(phone: str, body: str) -> str:
    """Webhook entry point for an unknown number. Returns the SMS reply ("" for none)."""
    body = (body or "").strip()
    if not _seen_before(phone):
        _log(phone, "in", body)
        _log(phone, "out", FIRST_REPLY, source="redirect")
        return FIRST_REPLY
    if not body:
        return ""
    if helpdesk.ACK_RE.match(body):
        _log(phone, "in", body)
        return ""

    def work():
        try:
            handle_text(phone, body)
        except Exception:
            logger.exception("Public help desk background handling failed")
            helpdesk._text_paul(f"Help desk error on a text from {_label(phone)}: {body}")

    threading.Thread(target=work, daemon=True).start()
    return HOLDING_REPLY


# --- emailing Paul ---------------------------------------------------------------

def _todays_thread(phone: str, who: str) -> list[tuple[datetime, str, str]]:
    phone = db.normalise_phone(phone)
    now = datetime.now(timezone.utc).astimezone(MELB)
    since = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    items: list[tuple[datetime, str, str]] = []
    try:
        rows = (db.get_client().table("public_messages").select("direction, body, created_at")
                .eq("phone", phone).gte("created_at", since.isoformat())
                .order("created_at").execute().data or [])
        for r in rows:
            t = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))
            items.append((t, who if r["direction"] == "in" else "Klarra", r["body"] or ""))
    except Exception:
        logger.exception("Public thread lookup failed")
    return items


def _email_question(q: dict, who: str) -> bool:
    if not helpdesk.email_ready():
        return False
    try:
        inbound = helpdesk._inbound_address()
        if "@" not in inbound:
            return False
        local, domain = inbound.split("@", 1)
        reply_to = f"{local.split('+')[0]}+P{q['id']}@{domain}"
        thread = _todays_thread(q["phone"], who)

        def t(x: datetime) -> str:
            return x.astimezone(MELB).strftime("%-I:%M%p").lower()

        esc = helpdesk._esc
        lines = [f"{t(x)}  {w}: {b}" for x, w, b in thread] or [f"{who}: {q['question']}"]
        subject = f"P{q['id']} unknown number {who}: {q['question'][:50]}"
        text = (f"An unknown number ({who}) asked something I can't answer:\n\n{q['question']}\n\n"
                "Today's texts:\n\n" + "\n".join(lines) +
                "\n\nReply to this email with your answer and I'll text them and learn it."
                f"\n(Or text me P{q['id']} + your answer.)")
        rows = "".join(
            f"<tr><td style='color:#888;padding:4px 10px 4px 0;white-space:nowrap;vertical-align:top'>{t(x)}</td>"
            f"<td style='padding:4px 0;vertical-align:top'><b>{esc(w)}:</b> {esc(b)}</td></tr>"
            for x, w, b in thread)
        html = (f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#222'>"
                f"<p>An unknown number ({esc(who)}) asked something I can't answer:</p>"
                f"<p style='font-size:16px;padding:10px 14px;background:#f4f1ec;border-radius:6px'>"
                f"{esc(q['question'])}</p><p><b>Today's texts</b></p>"
                f"<table style='border-collapse:collapse'>{rows}</table>"
                f"<p style='margin-top:20px'>Reply to this email with your answer and I'll text them "
                f"and learn it.<br><span style='color:#888'>(Or text me P{q['id']} + your answer.)"
                f"</span></p></div>")
        helpdesk.send_email(helpdesk.paul_email(), subject, text, html, reply_to=reply_to)
        return True
    except Exception:
        logger.exception("Public email for P%s failed, texting instead", q.get("id"))
        return False


def handle_email_reply(from_email: str, mailbox_hash: str, subject: str, answer: str) -> str | None:
    """Paul's emailed answer to a P question or the public round-up. None if not ours."""
    m = re.fullmatch(r"\s*p\s*(\d+)\s*", mailbox_hash or "", re.IGNORECASE) or \
        re.match(r"^\s*(?:(?:re|fw|fwd)\s*:\s*)*p(\d+) unknown number\b", subject or "", re.IGNORECASE)
    roundup = "unknown numbers overnight" in (subject or "").lower()
    if not m and not roundup:
        return None
    if not helpdesk.paul_email() or (from_email or "").strip().lower() != helpdesk.paul_email().lower():
        logger.warning("Public help desk email from %s ignored (not Paul)", from_email)
        return ""
    if not m:
        results = [handle_paul_answer(line.strip()) for line in (answer or "").splitlines()
                   if ANSWER_PATTERN.match(line.strip())]
        return "\n\n".join(r for r in results if r) or ""
    qid = int(m.group(1))
    if not (answer or "").strip():
        return f"Your reply for P{qid} looked empty, so nothing was sent."
    return handle_paul_answer(f"P{qid} {answer.strip()}")


# --- Paul answering ----------------------------------------------------------------

COMPOSE_SYSTEM = (
    "You are Klarra, the SMS assistant for Knightingale (a Melbourne aged care and NDIS "
    "care agency). Someone from the public texted, and Paul (the director) has told you "
    "how to respond. His answer may be terse. They have NOT seen any draft. Write:\n"
    "reply = the SMS you send them. Use ONLY what Paul said; add nothing. Warm, plain, "
    "brief, Australian English, no markdown, no em dashes. Never say or imply you "
    "checked with Paul.\n"
    "kb_question = their message as a general question anyone could send (no names or "
    "personal details).\n"
    "kb_answer = how to answer kb_question in future, general and standalone, using only "
    "what Paul said.\n"
    "saved_answer_wrong = true only if a saved answer was shown and Paul's answer shows "
    "it is wrong.\n"
    'Respond ONLY with JSON: {"reply":"...","kb_question":"...","kb_answer":"...","saved_answer_wrong":true|false}'
)


def _compose(q: dict, answer: str, saved: dict | None) -> dict:
    try:
        return helpdesk._json(helpdesk._claude(
            COMPOSE_SYSTEM,
            f"Conversation:\n{_history(q['phone']) or '(none)'}\n\n"
            f"Their message: \"{q['question']}\"\nYour draft: \"{q.get('draft_reply') or 'none'}\"\n"
            f"Saved answer used: {json.dumps(saved) if saved else 'none'}\n\nPaul's answer: \"{answer}\"",
            max_tokens=500,
        ))
    except Exception:
        logger.exception("Public compose failed, using Paul's answer as written")
        return {}


def handle_paul_answer(body: str) -> str | None:
    """Paul's 'P12 ...'. Returns his confirmation, or None if it isn't one of ours."""
    m = ANSWER_PATTERN.match(body or "")
    if not m:
        return None
    qid, answer = int(m.group(1)), m.group(2).strip()
    client = db.get_client()
    r = client.table("public_questions").select("*").eq("id", qid).limit(1).execute()
    if not r.data:
        return None
    q = r.data[0]
    who = _label(q["phone"])
    w = helpdesk._words(answer)

    if q["status"] == "auto_sent" and (not answer or w in helpdesk.YES_WORDS):
        client.table("public_questions").update({"paul_answer": answer or "ok"}).eq("id", qid).execute()
        return f"Thanks, noted P{qid} as right."
    if q["status"] not in ("pending", "draft", "auto_sent"):
        return f"P{qid} is already sorted."
    if not answer:
        return f"Reply P{qid} yes, or P{qid} + the right answer."

    if q["status"] == "draft" and w in helpdesk.YES_WORDS:
        draft = q.get("draft_reply") or ""
        if not _send(q, draft, "approved"):
            return f"Couldn't reach {who} just now. Try P{qid} yes again in a minute."
        kb_id = q.get("kb_id")
        if not kb_id:
            out = _compose(q, draft, None)
            if out.get("kb_question") and out.get("kb_answer"):
                kb_id = _save_kb(out["kb_question"], out["kb_answer"], "approved_draft", qid)
        _bump_kb(kb_id, "approvals")
        client.table("public_questions").update({
            "status": "approved", "paul_answer": answer, "reply_sent": draft,
            "kb_id": kb_id, "answered_at": _now(),
        }).eq("id", qid).execute()
        return f"Sent to {who}."

    if w in helpdesk.NO_WORDS:
        return f"What should I tell {who}? Reply P{qid} + the right answer."
    if q["status"] == "pending" and w in helpdesk.YES_WORDS:
        return f"I don't have an answer for P{qid} yet. Reply P{qid} + what to tell them."

    saved = None
    if q.get("kb_id"):
        s = (client.table("public_kb").select("id, question, answer")
             .eq("id", q["kb_id"]).limit(1).execute().data or [])
        saved = s[0] if s else None
    out = _compose(q, answer, saved)
    reply = helpdesk._clean(out.get("reply") or answer)
    replace_id = saved["id"] if saved and out.get("saved_answer_wrong") else None
    kb_id = _save_kb(out.get("kb_question") or q["question"], out.get("kb_answer") or answer,
                     "paul", qid, replace_id=replace_id)
    if saved and q["status"] in ("draft", "auto_sent"):
        _bump_kb(saved["id"], "corrections")
    if not _send(q, reply, "paul"):
        client.table("public_questions").update({"kb_id": kb_id}).eq("id", qid).execute()
        return f"Learnt it, but couldn't reach {who} just now. Try P{qid} again in a minute."
    client.table("public_questions").update({
        "status": "corrected" if q["status"] in ("draft", "auto_sent") else "answered",
        "paul_answer": answer, "reply_sent": reply, "kb_id": kb_id, "answered_at": _now(),
    }).eq("id", qid).execute()
    learnt = "Updated what I knew" if replace_id else ("Learnt it" if kb_id else "Couldn't save it")
    return f"{learnt} and texted {who}:\n{reply}"


# --- 5am round-up --------------------------------------------------------------------

def send_overnight_summary() -> int:
    """From 5am Melbourne: one email listing what she answered unknown numbers overnight."""
    hour = datetime.now(timezone.utc).astimezone(MELB).hour
    if not (5 <= hour < 21):
        return 0
    client = db.get_client()
    rows = (client.table("public_questions").update({"fyi_pending": False})
            .eq("fyi_pending", True).execute().data or [])
    if not rows:
        return 0
    rows.sort(key=lambda q: q["id"])
    body = "\n\n".join(f"P{q['id']} {_label(q['phone'])}: {q['question']}\nI replied: {q.get('reply_sent') or ''}"
                       for q in rows)
    footer = "If any were wrong, reply with P# + the right answer (one per line), or text me the same."
    try:
        if not helpdesk.email_ready():
            raise RuntimeError("email not set up")
        try:
            reply_to = helpdesk._inbound_address() or None
        except Exception:
            reply_to = None
        esc = helpdesk._esc
        items = "".join(
            f"<div style='margin:0 0 16px'><b>P{q['id']} {esc(_label(q['phone']))}:</b> {esc(q['question'])}"
            f"<div style='margin-top:4px;padding:8px 12px;background:#f4f1ec;border-radius:6px'>"
            f"{esc(q.get('reply_sent') or '')}</div></div>" for q in rows)
        html = (f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#222'>"
                f"<p>Overnight I answered {len(rows)} from unknown numbers:</p>{items}"
                f"<p style='color:#888'>{footer}</p></div>")
        helpdesk.send_email(helpdesk.paul_email(),
                            f"Klarra unknown numbers overnight: {len(rows)} answered",
                            f"Overnight I answered {len(rows)} from unknown numbers:\n\n{body}\n\n{footer}",
                            html, reply_to=reply_to)
    except Exception:
        logger.exception("Public overnight email failed, texting instead")
        helpdesk._text_paul(f"Overnight I answered {len(rows)} unknown numbers:\n\n{body[:1200]}\n\n{footer}")
    return len(rows)


def _loop() -> None:
    import time
    while True:
        try:
            send_overnight_summary()
        except Exception:
            logger.exception("Public overnight summary failed")
        time.sleep(60)


def start_worker() -> None:
    """Started by sms_orchestrator.py."""
    threading.Thread(target=_loop, name="public-helpdesk-summary", daemon=True).start()
