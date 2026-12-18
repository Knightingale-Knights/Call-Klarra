"""
Roster checks: Klarra texts the carers rostered on given days (e.g. Christmas and Boxing Day)
to make sure they're still ok to work them, and tells Paul about anyone who isn't.

Rows are queued in `roster_checks` (one per carer per batch, with the message already written
and a send_after time); this worker sends them once send_after has passed.

Replies (routed here by sms_webhook while a check is open, 7 days):
  A clear yes ("yes", "yep all good", "no worries")  -> marked yes, carer thanked. Nothing to Paul.
  Anything else (a no, "can't", a question)          -> marked not_ok, the carer is told Paul will
                                                        be in touch, and Paul gets their reply to cover.
  No reply by followup_at (if set)                    -> one follow-up text (followup_message).
  No reply by the batch's deadline                   -> Paul gets one text listing them.

Table: roster_checks (batch, carer_id, first_name, phone, days, message, send_after, deadline,
status queued|sent|yes|not_ok|failed, reply, sent_at, replied_at, deadline_alerted).
Started by sms_orchestrator.py (start_worker).
"""

import os
import time
import logging
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import anthropic

import db

logger = logging.getLogger("roster_check")

MELB = ZoneInfo("Australia/Melbourne")
ADMIN_PHONE = "+61426512584"
POLL_SECONDS = 60
REPLY_WINDOW_DAYS = 7
MODEL = os.environ.get("HELPDESK_MODEL", "claude-haiku-4-5").strip()

YES = {"yes", "y", "yep", "yeah", "yup", "sure", "ok", "okay", "all good", "no worries", "no problem",
       "that's fine", "thats fine", "fine", "all good thanks", "yes thanks", "yes thank you", "of course",
       "definitely", "absolutely", "sounds good", "perfect", "great", "no dramas", "confirmed", "confirm"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _norm(text: str) -> str:
    return " ".join((text or "").lower().replace("!", " ").replace(".", " ").replace(",", " ").split())


def _log(phone, direction, body):
    try:
        db.get_client().table("helpdesk_messages").insert({
            "phone": db.normalise_phone(phone), "direction": direction, "body": body, "source": "roster_check",
        }).execute()
    except Exception:
        logger.exception("Could not log roster check message")


def _text_paul(body: str) -> None:
    try:
        db.send_sms(ADMIN_PHONE, body)
    except Exception:
        logger.exception("Could not text Paul about a roster check")


def _is_yes(question: str, reply: str) -> bool:
    """True only for a clear yes to working the shift. Plain answers are matched directly;
    anything longer is judged by Claude, and an error counts as not a yes (Paul then checks)."""
    t = _norm(reply)
    if t in YES:
        return True
    if not t:
        return False
    try:
        msg = anthropic.Anthropic().messages.create(
            model=MODEL, max_tokens=5,
            system=("A care agency texted a carer the message below, asking if they're still ok to work "
                    "the shifts they're rostered on. Decide whether the carer's reply clearly confirms "
                    "they will work all of them. Answer YES only if it does, with no conditions, doubts or "
                    "questions. Otherwise answer NO. Reply with YES or NO only."),
            messages=[{"role": "user", "content": f"Message: {question}\n\nCarer's reply: {reply}"}],
        )
        return msg.content[0].text.strip().upper().startswith("YES")
    except Exception:
        logger.exception("Could not classify roster check reply")
        return False


# ---- sending -------------------------------------------------------------------------

def send_due() -> int:
    rows = (db.get_client().table("roster_checks").select("*")
            .eq("status", "queued").lte("send_after", _now().isoformat()).execute().data or [])
    sent = 0
    for r in rows:
        # Claim it first so a second worker can't send it too.
        claimed = (db.get_client().table("roster_checks").update({"status": "sending"})
                   .eq("id", r["id"]).eq("status", "queued").execute().data)
        if not claimed:
            continue
        try:
            db.send_sms(r["phone"], r["message"])
            db.get_client().table("roster_checks").update({"status": "sent", "sent_at": _now().isoformat()}).eq("id", r["id"]).execute()
            _log(r["phone"], "out", r["message"])
            sent += 1
        except Exception:
            logger.exception("Roster check text failed for %s", r.get("first_name"))
            db.get_client().table("roster_checks").update({"status": "failed"}).eq("id", r["id"]).execute()
    return sent


def send_followups() -> int:
    """One follow-up text to carers who haven't replied by their followup_at."""
    rows = (db.get_client().table("roster_checks").select("*")
            .eq("status", "sent").is_("followup_sent_at", "null").not_.is_("followup_message", "null")
            .lte("followup_at", _now().isoformat()).execute().data or [])
    sent = 0
    for r in rows:
        claimed = (db.get_client().table("roster_checks").update({"followup_sent_at": _now().isoformat()})
                   .eq("id", r["id"]).is_("followup_sent_at", "null").execute().data)
        if not claimed:
            continue
        try:
            db.send_sms(r["phone"], r["followup_message"])
            _log(r["phone"], "out", r["followup_message"])
            sent += 1
        except Exception:
            logger.exception("Roster check follow-up failed for %s", r.get("first_name"))
    return sent


def alert_no_replies() -> None:
    """Once a batch's deadline passes, one text to Paul naming everyone who hasn't replied."""
    due = (db.get_client().table("roster_checks").select("batch")
           .lte("deadline", _now().isoformat()).eq("deadline_alerted", False).execute().data or [])
    for batch in sorted({d["batch"] for d in due}):
        rows = (db.get_client().table("roster_checks").select("*").eq("batch", batch).execute().data or [])
        quiet = [r for r in rows if r["status"] in ("sent", "queued", "sending", "failed")]
        if quiet:
            names = "; ".join(f"{r['first_name']} ({r['days']})" + (" [text failed]" if r["status"] == "failed" else "")
                              for r in quiet)
            chased = " (after a follow-up text)" if any(r.get("followup_sent_at") for r in quiet) else ""
            _text_paul(f"{batch} check: still no reply{chased} from {names}. Please arrange cover.")
        else:
            _text_paul(f"{batch} check: everyone has replied.")
        db.get_client().table("roster_checks").update({"deadline_alerted": True}).eq("batch", batch).execute()


def _loop() -> None:
    while True:
        for step in (send_due, send_followups, alert_no_replies):
            try:
                step()
            except Exception:
                logger.exception("Roster check %s failed", step.__name__)
        time.sleep(POLL_SECONDS)


def start_worker() -> None:
    threading.Thread(target=_loop, name="roster-checks", daemon=True).start()


# ---- replies -------------------------------------------------------------------------

def open_check(phone: str) -> dict | None:
    since = (_now() - timedelta(days=REPLY_WINDOW_DAYS)).isoformat()
    r = (db.get_client().table("roster_checks").select("*")
         .eq("phone", db.normalise_phone(phone)).eq("status", "sent")
         .gte("sent_at", since).order("sent_at", desc=True).limit(1).execute())
    return r.data[0] if r.data else None


def handle_reply(phone: str, body: str) -> str | None:
    """A carer's reply to an open roster check. Returns Klarra's reply, or None if there's
    no open check on this number (caller carries on with normal routing)."""
    check = open_check(phone)
    if not check:
        return None
    _log(phone, "in", body)
    ok = _is_yes(check["message"], body)
    db.get_client().table("roster_checks").update({
        "status": "yes" if ok else "not_ok", "reply": body, "replied_at": _now().isoformat(),
    }).eq("id", check["id"]).execute()
    name = check["first_name"]
    if ok:
        reply = f"Thanks {name}, much appreciated!"
        if check.get("deadline_alerted"):
            _text_paul(f"{check['batch']} check: {name} ({check['days']}) replied yes after the deadline: \"{body.strip()[:200]}\"")
    else:
        reply = f"Thanks {name}, no problem. Paul will be in touch."
        late = " (after the deadline)" if check.get("deadline_alerted") else ""
        _text_paul(f"{check['batch']} check: {name} ({check['days']}) replied{late}: \"{body.strip()[:300]}\". Please arrange cover.")
    _log(phone, "out", reply)
    return reply
