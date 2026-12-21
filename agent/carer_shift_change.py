"""
Carers texting Klarra about their own shifts (Paul, Nov 2026):

  * Move a shift ("can I move my Thursday shift to Friday at the same time", "can my
    Thursday 1000 shift be 0800 Friday", "can I move my shift to 2pm today"): Klarra
    moves it straight away in the Knightingale app, confirms with the carer and texts
    Paul an FYI.
  * Can't do a shift ("I can't do my Friday shift, can you find a replacement"):
    Klarra texts Paul the shift and the first names of the carers she would ask, with
    a short code (e.g. C3F9A). Nobody is contacted until he replies:
      - "C3F9A Amy, Ben": offers it to those carers, one at a time in that order,
        30 minutes each. The first YES gets the shift (the original carer comes off
        it); if no one takes it, Paul is told and the original carer stays rostered.
      - "C3F9A me": he sorts it himself, nobody is contacted.
    With only one request waiting, the code can be left off.

Shifts live in the Knightingale app; everything goes through its /api/klarra/roster
endpoint, which only lets a carer see and change their own shifts (matched by phone).
Texts are kept to one SMS segment where possible.

Entry points:
  wants(phone, body)        cheap check: shift-change wording, or a conversation in progress
  start(phone, body, carer) webhook: returns the reply, "" (reply will be texted), or None
                            (not a shift request: carry on to the help desk)
  active_offer(phone)       a cover offer waiting on this number's YES/NO
  handle_offer_reply(...)   that YES/NO
  start_worker()            the 30-minute offer cascade (run by sms_orchestrator.py)
"""

import os
import re
import json
import time
import logging
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import anthropic
import requests

import db
import helpdesk

logger = logging.getLogger("knightingale-carer-shifts")

MODEL = "claude-sonnet-4-6"
MELB = ZoneInfo("Australia/Melbourne")
APP_URL = (os.environ.get("CARERTEXTS_URL") or "https://app.knightingale.com.au").rstrip("/")
APP_SECRET = (os.environ.get("CARERTEXTS_SECRET") or "").strip()
THREAD_MINUTES = 30
MAX_STEPS = 8
DEADLINE_SECONDS = 11
OFFER_MINUTES = 30
SOON_HOURS = 48
NOT_SHIFT = object()

WORDS = re.compile(
    r"\b(shift|shifts|move|moved|swap|reschedul\w*|replace\w*|cover|instead|"
    r"can'?t (do|make|work)|cannot (do|make|work)|unable to (do|make|work)|change my)\b", re.I)


# --- the app ----------------------------------------------------------------

def _app(action: str, **fields) -> dict:
    """POST to the app's /api/klarra/roster. Returns its JSON, or {"error": ...}."""
    if not APP_SECRET:
        return {"error": "CARERTEXTS_SECRET is not set on this service"}
    body = {"action": action, **{k: v for k, v in fields.items() if v not in (None, "")}}
    try:
        r = requests.post(f"{APP_URL}/api/klarra/roster", json=body,
                          headers={"Authorization": f"Bearer {APP_SECRET}"}, timeout=30)
        data = r.json()
    except Exception as e:
        return {"error": f"app unreachable: {e}"}
    if not data.get("ok"):
        return {"error": data.get("error") or f"app returned HTTP {r.status_code}"}
    data.pop("ok", None)
    return data


# --- small helpers -----------------------------------------------------------

def _first(name: str | None) -> str:
    return (name or "").strip().split(" ")[0] or "there"


def _short_name(name: str | None) -> str:
    """'Jane Smith' -> 'Jane S'."""
    parts = (name or "").split()
    if not parts:
        return ""
    return parts[0] + (f" {parts[-1][0]}" if len(parts) > 1 else "")


def _pretty_day(day: str) -> str:
    d = datetime.strptime(day, "%Y-%m-%d")
    return d.strftime("%a ") + str(d.day) + d.strftime(" %b")


def describe(s: dict) -> str:
    """'Thu 26 Nov 10:00-14:00 with Jane S' (or 'at Port Melbourne')."""
    who = f"with {_short_name(s.get('participant'))}" if s.get("participant") else (
        f"at {s['location']}" if s.get("location") else "")
    return f"{_pretty_day(s['day'])} {s.get('start')}-{s.get('end')} {who}".strip()


def _text(phone: str, body: str, source: str = "shift_change") -> None:
    try:
        db.send_sms(phone, body)
        helpdesk._log(phone, "out", body, source=source)
    except Exception:
        logger.exception("Failed to text %s", phone)


def _text_paul(body: str) -> None:
    try:
        db.send_sms(helpdesk.ADMIN_PHONE, body)
    except Exception:
        logger.exception("Failed to text Paul")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


# --- conversation memory (a carer answering "which shift?") ---------------------

def _load_thread(phone: str) -> list:
    try:
        r = (db.get_client().table("carer_shift_threads").select("messages, updated_at")
             .eq("phone", phone).limit(1).execute())
    except Exception:
        logger.exception("Could not load carer shift thread")
        return []
    if not r.data:
        return []
    row = r.data[0]
    try:
        updated = datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))
        if _now_utc() - updated > timedelta(minutes=THREAD_MINUTES):
            return []
    except Exception:
        return []
    return row.get("messages") or []


def _save_thread(phone: str, messages: list) -> None:
    try:
        db.get_client().table("carer_shift_threads").upsert({
            "phone": phone, "messages": messages[-8:], "updated_at": _now_utc().isoformat(),
        }).execute()
    except Exception:
        logger.exception("Could not save carer shift thread")


def _close_thread(phone: str) -> None:
    try:
        db.get_client().table("carer_shift_threads").delete().eq("phone", phone).execute()
    except Exception:
        logger.exception("Could not close carer shift thread")


def wants(phone: str, body: str) -> bool:
    """Shift-change wording, or the carer is answering a question Klarra just asked."""
    return bool(WORDS.search(body or "")) or bool(_load_thread(db.normalise_phone(phone) or phone))


# --- the agent -----------------------------------------------------------------

TOOLS = [
    {
        "name": "my_shifts",
        "description": "The carer's own shifts between two dates (inclusive). Returns id, day, start, end, participant, location.",
        "input_schema": {"type": "object", "properties": {
            "from_date": {"type": "string", "description": "YYYY-MM-DD"},
            "to_date": {"type": "string", "description": "YYYY-MM-DD"},
        }, "required": ["from_date", "to_date"]},
    },
    {
        "name": "move_shift",
        "description": ("Move one of the carer's shifts to another day and/or other times. Anything left out "
                        "stays the same. Writes real data. Get the id from my_shifts."),
        "input_schema": {"type": "object", "properties": {
            "shift_id": {"type": "string"},
            "date": {"type": "string", "description": "New date YYYY-MM-DD, if it moves"},
            "start_time": {"type": "string", "description": "New start, 24 hour HH:MM"},
            "end_time": {"type": "string", "description": "New end, 24 hour HH:MM"},
        }, "required": ["shift_id"]},
    },
    {
        "name": "cant_do_shift",
        "description": ("The carer can't do one of their shifts and needs cover. Klarra handles the rest "
                        "(tells the office, or offers it to other carers). Get the id from my_shifts."),
        "input_schema": {"type": "object", "properties": {"shift_id": {"type": "string"}}, "required": ["shift_id"]},
    },
    {
        "name": "not_a_shift_request",
        "description": "The text isn't asking to move a shift or for cover (any other question goes to the help desk).",
        "input_schema": {"type": "object", "properties": {}},
    },
]


def _system(carer_name: str) -> str:
    now = datetime.now(MELB)
    days = "\n".join(f"  {(now + timedelta(days=i)).strftime('%A %d %b %Y')} = {(now + timedelta(days=i)).strftime('%Y-%m-%d')}"
                     for i in range(15))
    return (
        "You are Klarra, the SMS assistant for Knightingale (Melbourne aged care and NDIS staffing). "
        f"The carer {carer_name} is texting you about their own shifts. Now: {now.strftime('%A %d %b %Y %H:%M')} Melbourne.\n"
        f"Dates:\n{days}\n"
        "A weekday means the next one (today counts if it's today and the shift hasn't started).\n\n"
        "Two things you can do:\n"
        "1. Move a shift: find it with my_shifts, then call move_shift once with every change. "
        "'Same time' keeps the times. If only a new start is given, keep the same length. "
        "Times are 24 hour (1000 = 10:00, 2pm = 14:00).\n"
        "2. The carer can't do a shift / wants a replacement: find it with my_shifts, then call cant_do_shift.\n"
        "If more than one shift could match, or something essential is missing, ask ONE short question. "
        "If the text isn't about moving a shift or needing cover, call not_a_shift_request.\n"
        "Never offer anything else. After a tool succeeds, reply with one short SMS (under 160 characters, "
        "plain text, no emojis, no em dashes) confirming what happened, using the details the tool returned. "
        "If a tool returns an error, tell the carer simply and suggest they contact the office. "
        "Never mention Paul or that you checked with anyone."
    )


def _run_agent(phone: str, body: str, carer: dict) -> object:
    """Returns the reply text, or NOT_SHIFT."""
    name = f"{carer.get('first_name') or ''} {carer.get('last_name') or ''}".strip() or "the carer"
    key = db.normalise_phone(phone) or phone
    history = _load_thread(key)
    user_msg = {"role": "user", "content": body}
    messages = history + [user_msg]
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    done = False
    for _ in range(MAX_STEPS):
        resp = client.messages.create(model=MODEL, max_tokens=800, system=_system(name),
                                      tools=TOOLS, messages=messages)
        if resp.stop_reason != "tool_use":
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            if not text:
                return NOT_SHIFT
            if done:
                _close_thread(key)
            else:
                _save_thread(key, history + [user_msg, {"role": "assistant", "content": text}])
            return text
        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for b in resp.content:
            if b.type != "tool_use":
                continue
            if b.name == "not_a_shift_request":
                if history:
                    _close_thread(key)
                return NOT_SHIFT
            logger.info("Carer shift tool %s %s", b.name, b.input)
            out = _call(b.name, b.input, phone=key, carer_name=name)
            if b.name in ("move_shift", "cant_do_shift") and not out.get("error"):
                done = True
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(out, default=str)[:6000]})
        messages.append({"role": "user", "content": results})
    return "Sorry, I couldn't sort that out. Please contact the office."


def _call(tool: str, args: dict, phone: str, carer_name: str) -> dict:
    if tool == "my_shifts":
        return _app("carer_shifts", phone=phone, **{"from": args.get("from_date"), "to": args.get("to_date")})
    if tool == "move_shift":
        r = _app("carer_move", phone=phone, id=args.get("shift_id"), day=args.get("date"),
                 start=args.get("start_time"), end=args.get("end_time"))
        if not r.get("error"):
            before = {**r["before"], "participant": r.get("participant")}
            after = {**r["after"], "participant": r.get("participant")}
            note = f"FYI {carer_name} moved {describe(before)} to {_pretty_day(after['day'])} {after['start']}-{after['end']}."
            if r.get("warnings"):
                note += " " + " ".join(r["warnings"])
            _text_paul(note)
        return r
    if tool == "cant_do_shift":
        return _cant_do(phone, args.get("shift_id"), carer_name)
    return {"error": "unknown tool"}


def _cant_do(phone: str, shift_id: str, carer_name: str) -> dict:
    """Never offers cover on its own: texts Paul the shift and who Klarra would ask,
    then waits for his reply (names in order, or 'me' to sort it himself)."""
    info = _app("replacement_info", phone=phone, id=shift_id)
    if info.get("error"):
        return info
    s = info["shift"]
    desc = describe(s)
    done = {"result": "The office has been told and will sort cover. The carer stays rostered until then.", "shift": desc}
    candidates = info.get("candidates") or []
    if not candidates:
        _text_paul(f"{carer_name} can't do {desc}. No available carers to offer it to, please find cover.")
        return done
    c = db.get_client()
    rep = c.table("carer_replacements").insert({
        "shift_id": s["id"], "original_carer": info.get("carer_id") or "", "original_phone": phone,
        "original_name": carer_name, "shift_desc": desc, "status": "awaiting_paul",
    }).execute().data[0]
    c.table("carer_replacement_offers").insert([
        {"replacement_id": rep["id"], "carer_id": x["id"], "phone": db.normalise_phone(x["phone"]) or x["phone"],
         "name": x["name"], "rank": i} for i, x in enumerate(candidates)
    ]).execute()
    code = _code(rep)
    names = ", ".join(_first(x["name"]) for x in candidates)
    _text_paul(f"{code}: {carer_name} can't do {desc}. I plan to contact: {names}. "
               f"Reply {code} + names in the order to ask, or {code} me to do it yourself.")
    return done


# --- Paul's reply to a cover request -------------------------------------------

CODE_RE = re.compile(r"^\s*C([0-9a-f]{4})\b[\s:,.-]*(.*)$", re.I | re.S)
MYSELF_RE = re.compile(
    r"^(me|myself|i'?ll do it|i will do it|i'?ll do it myself|i will do it myself|"
    r"i'?ll sort it|i will sort it|leave it( with me)?|i'?ve got it|i got it)[.! ]*$", re.I)


def _code(rep: dict) -> str:
    return "C" + str(rep["id"])[:4].upper()


def _awaiting() -> list:
    try:
        return (db.get_client().table("carer_replacements").select("*")
                .eq("status", "awaiting_paul").order("created_at").execute().data or [])
    except Exception:
        logger.exception("Could not load cover requests awaiting Paul")
        return []


def _split_names(text: str) -> list:
    chunks = [x.strip(" .!") for x in re.split(r",|\n|;|\bthen\b|\band\b|&|\d+[.)]", text, flags=re.I)]
    return [x for x in chunks if x]


def _match(chunk: str, offers: list) -> list:
    """Offers whose carer matches a typed name: full name first, then first name."""
    t = chunk.lower()
    full = [o for o in offers if (o["name"] or "").lower().strip() == t]
    if full:
        return full
    return [o for o in offers if _first(o["name"]).lower() == t
            or (o["name"] or "").lower().startswith(t + " ")]


def _resolve(text: str, offers: list):
    """Returns (ordered offers, problems)."""
    picked, problems = [], []
    for chunk in _split_names(text):
        hits = _match(chunk, offers)
        if not hits and " " in chunk:
            for word in chunk.split():  # "Amy Ben Cara" typed without commas
                w = _match(word, offers)
                if len(w) == 1:
                    hits_word = w[0]
                    if hits_word not in picked:
                        picked.append(hits_word)
                else:
                    problems.append(word)
            continue
        if len(hits) == 1:
            if hits[0] not in picked:
                picked.append(hits[0])
        elif len(hits) > 1:
            problems.append(f"{chunk} (more than one, use full name)")
        else:
            problems.append(chunk)
    return picked, problems


def handle_paul_cover_reply(body: str) -> str | None:
    """Paul replying to a cover request. None if the text isn't one (caller carries on)."""
    pending = _awaiting()
    if not pending:
        return None
    m = CODE_RE.match(body or "")
    strict = False
    if m:
        rep = next((r for r in pending if str(r["id"]).lower().startswith(m.group(1).lower())), None)
        if not rep:
            return None
        rest = m.group(2).strip()
    elif len(pending) == 1:
        rep, rest, strict = pending[0], (body or "").strip(), True
    else:
        return None
    code = _code(rep)
    c = db.get_client()
    now = _now_utc().isoformat()

    if MYSELF_RE.match(rest):
        c.table("carer_replacement_offers").update({"status": "skipped"}).eq(
            "replacement_id", rep["id"]).eq("status", "pending").execute()
        c.table("carer_replacements").update({"status": "manual", "finished_at": now}).eq("id", rep["id"]).execute()
        return f"OK, {code} is yours. I won't contact anyone about {rep['original_name']}'s {rep['shift_desc']}."

    offers = (c.table("carer_replacement_offers").select("*").eq("replacement_id", rep["id"])
              .order("rank").execute().data or [])
    if not rest:
        return f"Reply {code} + names in order, or {code} me."
    picked, problems = _resolve(rest, offers)
    if strict and (problems or not picked):
        return None  # no code and not clearly names: let normal routing have it
    if problems or not picked:
        listed = ", ".join(_first(o["name"]) for o in offers)
        return (f"{code}: couldn't match {', '.join(problems) or rest}. Nothing sent. "
                f"I can contact: {listed}.")

    for i, o in enumerate(picked):
        c.table("carer_replacement_offers").update({"rank": i, "status": "pending"}).eq("id", o["id"]).execute()
    chosen = {o["id"] for o in picked}
    for o in offers:
        if o["id"] not in chosen:
            c.table("carer_replacement_offers").update({"status": "skipped"}).eq("id", o["id"]).execute()
    c.table("carer_replacements").update({"status": "searching"}).eq("id", rep["id"]).execute()
    threading.Thread(target=_tick_one, args=(rep["id"],), daemon=True).start()
    order = ", ".join(_first(o["name"]) for o in picked)
    return f"On it. {code}: asking {order}, in that order, 30 mins each."


def start(phone: str, body: str, carer: dict) -> str | None:
    """Webhook entry. Twilio waits ~15s: if the agent isn't done in time, its reply is
    texted when ready ("" returned). None means it's not a shift request."""
    box = {"done": False, "late": False}
    lock = threading.Lock()

    def finish(result):
        if result is NOT_SHIFT:
            try:
                helpdesk.handle_carer_text(phone, body, carer=carer)
            except Exception:
                logger.exception("Help desk fallback failed")
        elif result:
            helpdesk._log(phone, "in", body, nurse_id=carer.get("id"), source="shift_change")
            _text(phone, result)

    def work():
        try:
            result = _run_agent(phone, body, carer)
        except Exception:
            logger.exception("Carer shift agent failed")
            result = NOT_SHIFT
        with lock:
            box.update(done=True, result=result)
            late = box["late"]
        if late:
            finish(result)

    threading.Thread(target=work, daemon=True).start()
    deadline = time.time() + DEADLINE_SECONDS
    while time.time() < deadline:
        with lock:
            if box["done"]:
                break
        time.sleep(0.2)
    with lock:
        if not box["done"]:
            box["late"] = True
            return ""
    result = box["result"]
    if result is NOT_SHIFT:
        return None
    helpdesk._log(phone, "in", body, nurse_id=carer.get("id"), source="shift_change")
    helpdesk._log(phone, "out", result, source="shift_change")
    return result


# --- the cover cascade -------------------------------------------------------

def _offer_text(name: str, desc: str) -> str:
    return f"Hi {_first(name)}, can you take a shift {desc}? Reply YES or NO within 30 mins. Klarra"


def _tick_one(rep_id: str) -> None:
    """Move one search along: time out a silent offer, text the next carer, or give up."""
    c = db.get_client()
    rows = c.table("carer_replacements").select("*").eq("id", rep_id).limit(1).execute().data
    if not rows or rows[0]["status"] != "searching":
        return
    rep = rows[0]
    offers = (c.table("carer_replacement_offers").select("*").eq("replacement_id", rep_id)
              .order("rank").execute().data or [])
    live = [o for o in offers if o["status"] == "offered"]
    for o in live:
        sent = datetime.fromisoformat(str(o["offered_at"]).replace("Z", "+00:00"))
        if _now_utc() - sent < timedelta(minutes=OFFER_MINUTES):
            return  # still waiting on this one
        c.table("carer_replacement_offers").update({"status": "no_reply"}).eq("id", o["id"]).execute()
    nxt = next((o for o in offers if o["status"] == "pending"), None)
    if nxt:
        c.table("carer_replacement_offers").update(
            {"status": "offered", "offered_at": _now_utc().isoformat()}).eq("id", nxt["id"]).execute()
        _text(nxt["phone"], _offer_text(nxt["name"], rep["shift_desc"]), source="cover_offer")
        return
    c.table("carer_replacements").update(
        {"status": "exhausted", "finished_at": _now_utc().isoformat()}).eq("id", rep_id).execute()
    _text_paul(f"No one took {rep['original_name']}'s {rep['shift_desc']}. They're still rostered, please find cover.")
    _text(rep["original_phone"], f"Hi {_first(rep['original_name'])}, I couldn't find cover for {rep['shift_desc']} yet. The team will be in touch.")


def _loop() -> None:
    while True:
        try:
            rows = (db.get_client().table("carer_replacements").select("id")
                    .eq("status", "searching").execute().data or [])
            for r in rows:
                _tick_one(r["id"])
        except Exception:
            logger.exception("Cover cascade tick failed")
        time.sleep(30)


def start_worker() -> None:
    threading.Thread(target=_loop, name="carer-cover", daemon=True).start()


def active_offer(phone: str) -> dict | None:
    phone = db.normalise_phone(phone) or phone
    try:
        r = (db.get_client().table("carer_replacement_offers").select("*, carer_replacements(*)")
             .eq("phone", phone).eq("status", "offered").order("offered_at", desc=True).limit(1).execute())
    except Exception:
        logger.exception("Could not look up cover offer")
        return None
    return r.data[0] if r.data else None


def _yes_no(text: str) -> str | None:
    t = (text or "").strip().lower().strip("!. ")
    if re.match(r"^(yes|y|yeah|yep|yup|sure|ok|okay|i can|can do)\b", t):
        return "yes"
    if re.match(r"^(no|n|nah|nope|sorry|can'?t|cannot|unable)\b", t):
        return "no"
    return None


def handle_offer_reply(offer: dict, body: str) -> str | None:
    """A carer replying to a cover offer. Returns the reply, or None if it isn't a YES/NO."""
    ans = _yes_no(body)
    if not ans:
        return None
    c = db.get_client()
    rep = offer.get("carer_replacements") or {}
    helpdesk._log(offer["phone"], "in", body, source="cover_offer")
    now = _now_utc().isoformat()
    if ans == "no":
        c.table("carer_replacement_offers").update({"status": "declined", "replied_at": now}).eq("id", offer["id"]).execute()
        threading.Thread(target=_tick_one, args=(rep.get("id"),), daemon=True).start()
        return "No worries, thanks for letting me know."
    if rep.get("status") != "searching":
        c.table("carer_replacement_offers").update({"status": "too_late", "replied_at": now}).eq("id", offer["id"]).execute()
        return "Thanks, but that shift has already been covered."
    r = _app("reassign_shift", id=rep["shift_id"], from_carer=rep["original_carer"], to_carer=offer["carer_id"])
    if r.get("error"):
        c.table("carer_replacements").update({"status": "failed", "finished_at": now}).eq("id", rep["id"]).execute()
        c.table("carer_replacement_offers").update({"status": "too_late", "replied_at": now}).eq("id", offer["id"]).execute()
        _text_paul(f"{offer['name']} said yes to {rep['original_name']}'s {rep['shift_desc']}, but it couldn't be given to them: {r['error']}"[:300])
        return "Thanks, but that shift has already been sorted."
    c.table("carer_replacement_offers").update({"status": "accepted", "replied_at": now}).eq("id", offer["id"]).execute()
    c.table("carer_replacements").update(
        {"status": "filled", "filled_by": offer["carer_id"], "finished_at": now}).eq("id", rep["id"]).execute()
    _text(rep["original_phone"], f"Hi {_first(rep['original_name'])}, good news: {_short_name(offer['name'])} is covering your {rep['shift_desc']}.")
    note = f"{offer['name']} is covering {rep['original_name']}'s {rep['shift_desc']}."
    if r.get("warnings"):
        note += " " + " ".join(r["warnings"])
    _text_paul(note)
    return f"Thanks {_first(offer['name'])}, the shift is yours: {rep['shift_desc']}."
