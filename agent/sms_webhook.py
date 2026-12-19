"""
SMS webhook — receives a facility's text, parses the shift request, logs it, replies.
The orchestrator picks it up and (for sms) texts the facility the result.

Also routes:
  - Paul's reply to a pending duplicate-shift review ('1' or '2') -> resolves it
    (deletes the losing shift from Supabase and Bubble, deactivates its recurring
    template if it had one) and immediately sends the next queued review, if any.
  - Two ad hoc admin commands from Paul's number: an availability query ("who can
    do EN AM Wednesday") and a targeted single-nurse text ("text Maria for the PM
    shift Thursday at Port Melbourne"), independent of the ranked cascade and of any
    shift_request.
  - A nurse replying YES/NO to an active offer (ranked cascade, or an ad hoc
    single-nurse offer) -> updates sms_nurse_offers / sms_adhoc_offers.
  - Paul replying OK to an admin-approval request -> updates sms_shift_state.

Routing order matters, and is deliberately this order:
  0a. Paul's reply to a pending duplicate-shift review — checked first on his
      number, narrowest possible match (only fires on a bare '1'/'2' AND an
      actual review currently awaiting his answer), so it can never accidentally
      swallow anything else.
  0b. Paul's natural language admin agent (admin_agent.py: availability, text one
      or more carers, replies; old fixed parser kept as fallback) — checked next on
      his number, ahead of a pending approval, so it isn't swallowed by that gate.
  1. Admin approval reply (narrow: only fires if there's a real pending approval).
  1b. A carer (not admin, not a facility) asking to check out early -> reply with a
      check-out link from the CarerTexts app. Only fires when Claude reads the text as
      that request, so everything else carries on below.
  2. An ACTIVE offer (cascade or ad hoc) on this number — wins over facility
     identity, because it means we are actively expecting a YES/NO from this exact
     number right now. This matters because in dev/test setups one phone number can
     simultaneously be a registered facility AND the stand-in nurse (both sharing
     KLARRA_DEV_PHONE) — without this priority, a nurse's genuine YES/NO gets
     swallowed by the facility-request parser instead of reaching the offer.
  3. Recognised facility -> shift-request parsing.
  4. Not a facility, but has past cascade-offer history -> a late YES still claims
     the shift if nobody else has, otherwise they're told another carer got it.
     (A late ad hoc reply is already caught by step 2 — an ad hoc offer stays
     'active' until answered.)
  5. A known carer (row in nurses) -> help desk (helpdesk.py): answers from saved
     answers or escalates to Paul as "Q12 ..."; Paul's "Q12 <answer>" reply is
     handled at the top of his admin routing, ahead of the admin agent.
  6. Otherwise (unknown number, e.g. prospective client) -> public_helpdesk.py: first
     text gets the email redirect, later texts its own answer bank / Paul as "P12".

Inbound calls hit /voice: a voicemail-style message, then hang up.

Run:  python agent/sms_webhook.py
"""

import os
import re
import json
import random
import threading
import logging

import certifi
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

from dotenv import load_dotenv
from flask import Flask, request, Response
import anthropic
import requests

import db
import knightingale_api
import admin_agent
import questionnaire_sms
import helpdesk
import public_helpdesk
import carer_shift_change
import carer_checkin
import roster_check
import reminders

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("knightingale-sms")

app = Flask(__name__)

API_BASE = knightingale_api.BASE  # the Knightingale app on Vercel, never Bubble

# Roles Knightingale staffs. Must match the values sync_bubble.py writes to
# nurses.role — get_candidate_pool matches on this string exactly, so a request
# parsed as a role no carer holds finds an empty pool.
STAFFED_ROLES = ["RN", "EN", "PCA", "DSW"]

ACK_REPLIES = [
    "Absolutely, working on this — one moment.",
    "Sure, we're on it.",
    "Not a problem. Just a moment please.",
    "Got it — on it now.",
    "Of course, leave it with me a sec.",
]


def _today_melb() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Australia/Melbourne")).strftime("%Y-%m-%d")


def parse_request(text: str) -> dict | None:
    """Use Claude to pull date/shift/role/times/facility from the text. Returns dict or None.

    The role list here must stay in step with STAFFED_ROLES. It previously offered only
    EN|RN, which meant a PCA request was silently coerced to the nearest allowed value
    and sent to the wrong carers — so the prompt now names every staffed role and is
    told to error rather than guess when the role is something else."""
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    msg = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=300,
        messages=[{
            "role": "user",
            "content": (
                "Extract a care shift request from this SMS. Knightingale staffs four roles: "
                "RN (registered nurse), EN (enrolled nurse), PCA (personal care assistant — "
                "also called AIN, PCW, or care worker), and DSW (disability support worker — "
                "also called support worker). Respond ONLY with JSON: "
                '{"date":"YYYY-MM-DD","shift_type":"Morning|Afternoon|Night",'
                '"role":"RN|EN|PCA|DSW",'
                '"start_time":"HH:MM or null","end_time":"HH:MM or null",'
                '"facility":"site name as written in the SMS, or null if none is mentioned"}. '
                "Use the role the SMS actually asks for. Never substitute a different role "
                "because one seems close — if the requested role is not one of the four "
                "above, or no role is stated, respond {\"error\":\"role\"}. "
                "start_time/end_time are 24-hour HH:MM if the SMS states or clearly implies "
                "specific times (e.g. '2-10pm', 'from 14:00'), otherwise null — do not guess. "
                "If you cannot determine date or shift_type, respond {\"error\":\"...\"}. "
                f"Today is {_today_melb()} (Australia/Melbourne). SMS: \"{text}\""
            ),
        }],
    )
    raw = msg.content[0].text.strip().replace("```json", "").replace("```", "").strip()
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if "error" in data:
        return None
    # Belt and braces: never log a request for a role we don't staff, even if the
    # model returns one anyway.
    role = str(data.get("role") or "").strip().upper()
    if role not in STAFFED_ROLES:
        logger.warning("Parsed unstaffed role %r from SMS: %s", data.get("role"), text)
        return None
    data["role"] = role
    return data


# Williamstown shift codes -> (shift_type, start, end). Mirrors admin_agent's table.
SHIFT_CODES = {
    "D6": ("Morning", "06:00", "14:00"),
    "D7": ("Morning", "07:00", "15:00"),
    "D9": ("Morning", "09:00", "17:00"),
    "A2": ("Afternoon", "14:00", "22:00"),
    "A3": ("Afternoon", "14:45", "22:15"),
}

MAX_PER_REQUEST = 10


def parse_requests(text: str) -> list | None:
    """Read a facility's free-text staffing request. Returns a list of request dicts
    (one per role/shift, each with a 'count'), or None if nothing usable was found.

    A request whose role is just "nurse" comes back with role 'NURSE' so the caller can
    ask RN or EN rather than guess. Williamstown codes (D6, D7, D9, A2, A3) fill in the
    shift type and times."""
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    msg = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=600,
        messages=[{
            "role": "user",
            "content": (
                "A care facility texted Knightingale (an aged care / NDIS staffing agency) "
                "asking for staff. Read it the way a human scheduler would, in any wording. "
                "The text may ask for several roles and/or several people.\n\n"
                "Roles: RN (registered nurse), EN (enrolled nurse), PCA (personal care "
                "assistant, also AIN, PCW, care worker), DSW (disability support worker, "
                "also support worker). If the text says just 'nurse' with no level, use "
                "role \"NURSE\". Never substitute one role for another. If a role is "
                "something else entirely, skip that item.\n\n"
                "Shift types: Morning, Afternoon, Night. Shift codes: D6, D7, D9 are "
                "Morning, A2 and A3 are Afternoon; if a code is given, put it in "
                "shift_code and set shift_type from it. 'x 2', '2 x', 'two' mean count 2; "
                "default count is 1. Dates: resolve 'tomorrow', weekday names, 'Monday' etc. "
                "to the next such day from today. If the text gives both a weekday and "
                "'tomorrow' they refer to the same day.\n\n"
                "Respond ONLY with JSON: "
                '{"requests":[{"date":"YYYY-MM-DD","shift_type":"Morning|Afternoon|Night",'
                '"role":"RN|EN|PCA|DSW|NURSE","count":1,"shift_code":"D7 or null",'
                '"start_time":"HH:MM or null","end_time":"HH:MM or null",'
                '"facility":"site name as written, or null if none is mentioned"}]}. '
                "start_time/end_time only if the text states or clearly implies specific "
                "times; otherwise null. If there is no usable staffing request, respond "
                '{"requests":[]}. '
                f"Today is {_today_melb()} (Australia/Melbourne). SMS: \"{text}\""
            ),
        }],
    )
    raw = msg.content[0].text.strip().replace("```json", "").replace("```", "").strip()
    try:
        items = json.loads(raw).get("requests") or []
    except Exception:
        return None

    out = []
    for it in items:
        role = str(it.get("role") or "").strip().upper()
        if role not in STAFFED_ROLES + ["NURSE"]:
            continue
        code = str(it.get("shift_code") or "").strip().upper()
        if code in SHIFT_CODES:
            stype, start, end = SHIFT_CODES[code]
            it["shift_type"] = it.get("shift_type") or stype
            it["start_time"] = it.get("start_time") or start
            it["end_time"] = it.get("end_time") or end
        if not it.get("date") or it.get("shift_type") not in ("Morning", "Afternoon", "Night"):
            continue
        try:
            count = int(it.get("count") or 1)
        except Exception:
            count = 1
        it["count"] = max(1, min(count, MAX_PER_REQUEST))
        it["role"] = role
        out.append(it)
    return out or None


def _create_requests(items: list, facility: dict, callback: str) -> Response:
    """Log one shift_request per person needed. Collins must name the target site."""
    resolved = []
    for it in items:
        target_id = facility["id"]
        if facility["slug"] == "collins":
            match = db.find_facility_by_name(it.get("facility"))
            if not match:
                return twiml_reply(
                    "Which site is this shift for? Please include the facility name, "
                    "e.g. 'EN morning shift tomorrow at Port Melbourne'."
                )
            target_id = match["id"]
        resolved.append((it, target_id))

    try:
        for it, target_id in resolved:
            for _ in range(it["count"]):
                db.create_shift_request(
                    facility_id=target_id,
                    callback_number=callback,
                    date=it["date"],
                    shift_type=it["shift_type"],
                    role=it["role"],
                    source="sms",
                    start_time=it.get("start_time"),
                    end_time=it.get("end_time"),
                )
    except Exception:
        logger.exception("Failed to log SMS request")
        return twiml_reply("Something went wrong logging your request. Please try calling instead.")
    return twiml_reply(random.choice(ACK_REPLIES))


def _handle_facility_text(body: str, facility: dict, from_number: str, callback: str) -> Response:
    """Natural-language facility intake, including the RN-or-EN follow-up."""
    pending = None
    try:
        pending = db.get_pending_requests(from_number)
    except Exception:
        logger.exception("Pending request lookup failed")

    if pending:
        m = re.search(r"\b(rn|en)\b|registered|enrolled", body.lower())
        if m:
            tok = m.group(1) or ("rn" if "registered" in m.group(0) else "en")
            level = tok.upper()
            for it in pending:
                if it["role"] == "NURSE":
                    it["role"] = level
            db.clear_pending_requests(from_number)
            return _create_requests(pending, facility, callback)
        # Not an answer: drop the held request and treat this as a fresh text.
        db.clear_pending_requests(from_number)

    items = parse_requests(body)
    if not items:
        return twiml_reply(
            "Sorry, I couldn't read that. Please text the date, shift "
            "(morning/afternoon/night) and role (RN/EN/PCA/DSW)."
        )

    if any(it["role"] == "NURSE" for it in items):
        db.save_pending_requests(from_number, items)
        return twiml_reply("RN or EN?")

    return _create_requests(items, facility, callback)


def parse_admin_command(text: str) -> dict:
    """
    Classify a text from Paul (the admin number) as one of two ad hoc commands, or
    neither. Both are separate from the normal facility shift-request flow and from
    the ranked SMS cascade — Command A just answers a question, Command B texts
    exactly one named carer with no ranking or shift_request involved.
    """
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    msg = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=300,
        messages=[{
            "role": "user",
            "content": (
                "This text is from Paul, the admin of Knightingale (an aged-care/NDIS "
                "staffing agency), to Klarra, his scheduling assistant. Decide which of "
                "two specific commands it is, or neither.\n\n"
                "Command A - AVAILABILITY QUERY: a question asking which carers of a "
                "role can do a shift. No specific carer is named. Roles: RN, EN, PCA, "
                "DSW. Shift blocks: AM=Morning, PM=Afternoon, NS=Night. Respond ONLY: "
                '{"type":"availability","role":"RN|EN|PCA|DSW",'
                '"shift_type":"Morning|Afternoon|Night","date":"YYYY-MM-DD"}\n\n'
                "Command B - TEXT A SPECIFIC NURSE: asks to text ONE named carer (a "
                "person's first name or full name appears) about a shift. Respond "
                'ONLY: {"type":"text_nurse","nurse_name":"as written",'
                '"facility":"site name as written, or null if not mentioned",'
                '"date":"YYYY-MM-DD","shift_type":"Morning|Afternoon|Night"}\n\n'
                "If it's a normal shift request reporting a role/date/site that needs "
                "covering — no named carer, not phrased as a question — or anything "
                "else, respond ONLY {\"type\":\"none\"}.\n\n"
                "Only use a YYYY-MM-DD date you can actually resolve from the message; "
                "if the date is unclear, respond {\"type\":\"none\"}.\n\n"
                f"Today is {_today_melb()} (Australia/Melbourne). Message: \"{text}\""
            ),
        }],
    )
    raw = msg.content[0].text.strip().replace("```json", "").replace("```", "").strip()
    try:
        return json.loads(raw)
    except Exception:
        return {"type": "none"}


def twiml_reply(text: str) -> Response:
    from xml.sax.saxutils import escape
    body = f'<?xml version="1.0" encoding="UTF-8"?><Response><Message>{escape(text)}</Message></Response>'
    return Response(body, mimetype="text/xml")


def _notify_facility_sms(req: dict, filled: bool, nurse_name: str | None):
    """Text the facility the result of an approved shift."""
    to = req.get("facility_callback_number")
    if not to:
        return
    if filled:
        body = (f"Good news — {nurse_name} is covering the "
                f"{req['shift_type'].lower()} shift on {db.pretty_date(req['date'])}.")
    else:
        body = (f"Sorry, no one was available for the {req['shift_type'].lower()} "
                f"shift on {db.pretty_date(req['date'])} yet. We'll keep trying.")
    try:
        db.send_sms(to, body)
    except Exception:
        logger.exception("Failed to send facility result SMS")


def _afterhours_now() -> bool:
    """True if 9pm–5am Melbourne, or dev (so it's always testable)."""
    if db.DEV:
        return True
    from datetime import datetime
    from zoneinfo import ZoneInfo
    h = datetime.now(ZoneInfo("Australia/Melbourne")).hour
    return h >= 21 or h < 5


ADMIN_PHONE = "+61426512584"

AFTERHOURS_INTRO = (
    "In order for Paul to do his best for you during the day, he needs to "
    "sleep at night. So he's entrusted after-hours messages to me, his AI assistant. "
    "My name is Klarra. If you let me know what's going on, I'll pass it on to Paul."
)

AFTERHOURS_SYSTEM = (
    "You are Klarra, Knightingale's friendly after-hours AI assistant, texting with someone "
    "whose number isn't a recognised facility. Knightingale is a Melbourne aged-care/NDIS "
    "nursing staffing agency; Paul runs it. Be warm, natural, easy-going, concise — "
    "this is SMS. Gather what's going on: who they are, the issue, which facility/person, and "
    "anything Paul needs to act in the morning. Ask one thing at a time. When you have "
    "enough, sign off warmly, e.g. that Paul starts around 5am and will get back to "
    "them then. When you have gathered enough and are signing off, end your message with the "
    "exact token [DONE] on its own at the very end (the user won't see it)."
)


def handle_afterhours_chat(phone: str, body: str) -> Response:
    """Run a multi-turn SMS conversation with an unknown afterhours caller."""
    thread = db.get_afterhours_thread(phone)
    messages = (thread or {}).get("messages", []) if thread else []

    # Brand-new thread: send the intro, seed history, wait for their reply.
    if not messages:
        messages = [{"role": "assistant", "content": AFTERHOURS_INTRO}]
        db.save_afterhours_thread(phone, messages)
        return twiml_reply(AFTERHOURS_INTRO)

    # If a prior thread was already wrapped up, start fresh on a new message.
    if thread and thread.get("done"):
        messages = [{"role": "assistant", "content": AFTERHOURS_INTRO}]
        db.save_afterhours_thread(phone, messages)
        return twiml_reply(AFTERHOURS_INTRO)

    messages.append({"role": "user", "content": body})

    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    resp = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=400,
        system=AFTERHOURS_SYSTEM,
        messages=messages,
    )
    reply = "".join(b.text for b in resp.content if b.type == "text").strip()

    done = "[DONE]" in reply
    reply = reply.replace("[DONE]", "").strip()
    messages.append({"role": "assistant", "content": reply})
    db.save_afterhours_thread(phone, messages, done=done)

    if done:
        _summarise_to_admin(phone, messages)

    return twiml_reply(reply)


def _summarise_to_admin(phone: str, messages: list):
    """Text Paul a summary of the after-hours conversation."""
    try:
        client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        transcript = "\n".join(f"{m['role']}: {m['content']}" for m in messages)
        resp = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=300,
            messages=[{"role": "user", "content": (
                "Summarise this after-hours enquiry for Paul in 2-4 short lines: who texted "
                "(number below), what they need, and anything urgent. Plain text.\n\n"
                f"Number: {phone}\n\n{transcript}"
            )}],
        )
        summary = "".join(b.text for b in resp.content if b.type == "text").strip()
        db.send_sms(ADMIN_PHONE, f"After-hours enquiry ({phone}):\n{summary}")
        t = db.get_afterhours_thread(phone)
        if t:
            db.save_afterhours_thread(phone, t["messages"], done=True, summarised=True)
    except Exception:
        logger.exception("Failed to summarise after-hours chat")


# --- SMS nurse-offer workflow routing ---

def _is_admin_number(phone: str) -> bool:
    admin = os.environ.get("KLARRA_DEV_PHONE", "").strip().strip('"').strip("'")
    phone = (phone or "").strip()
    return bool(admin) and phone == admin


def _parse_yes_no(text: str) -> str | None:
    t = text.strip().lower().strip("!.")
    if t in ("yes", "y", "yeah", "yep", "sure", "ok", "okay", "yup"):
        return "yes"
    if t in ("no", "n", "nah", "nope"):
        return "no"
    return None


def handle_admin_reply(body: str) -> Response | None:
    """If Paul has a pending approval and this looks like an OK, confirm it and
    return the reply. Returns None if there's nothing to approve (caller should
    fall through to normal handling)."""
    approval = db.get_pending_admin_approval()
    if not approval:
        return None
    if "ok" in body.strip().lower():
        db.mark_sms_state(approval["shift_request_id"], "confirmed", admin_approved_at="now()")
        return twiml_reply("Confirmed — texting the facility now.")
    # There's a pending approval but this reply doesn't read as an OK. Don't
    # silently swallow it, but don't mis-fire the confirm either.
    return twiml_reply("Reply OK to confirm the shift, or I'll keep waiting.")


def handle_availability_query(parsed: dict) -> Response:
    """Answer Paul's "who can do X" ad hoc query — a plain list, not a ranked pool,
    and not tied to any facility or shift_request."""
    role = str(parsed.get("role") or "").strip().upper()
    shift_type = parsed.get("shift_type")
    date = parsed.get("date")
    if role not in STAFFED_ROLES or not shift_type or not date:
        return twiml_reply(
            "Sorry, I need a role (RN/EN/PCA/DSW), a shift (AM/PM/NS) and a date to "
            "check availability."
        )
    nurses = db.get_available_nurses(date, shift_type, role)
    if not nurses:
        return twiml_reply(f"No {role} carers available {shift_type} on {db.pretty_date(date)}.")
    names = ", ".join(n["first_name"] for n in nurses)
    return twiml_reply(f"{role} available {shift_type} {db.pretty_date(date)}: {names}")


def adhoc_offer_message(nurse: dict, facility: dict, date: str, shift_type: str) -> str:
    return (
        f"Hi {nurse['first_name']}, I've got a shift at {facility['name']} "
        f"on {db.short_date(date)} ({shift_type}). Reply YES if you'd like it or "
        f"NO to pass. Thanks"
    )


def handle_text_nurse_command(parsed: dict) -> Response:
    """Text exactly one named carer about one shift. No ranking, no shift_request —
    db.send_sms already respects KLARRA_MODE, so this is blocked in mid (nurses are
    never contacted in mid) and redirected to the dev phone in dev, same as everywhere
    else."""
    name = parsed.get("nurse_name")
    date = parsed.get("date")
    shift_type = parsed.get("shift_type")
    facility_name = parsed.get("facility")

    if not (name and date and shift_type):
        return twiml_reply("Sorry, I need the carer's name, a date and a shift (AM/PM/NS).")

    nurse, candidates = db.find_nurse_by_name(name)
    if candidates:
        opts = "; ".join(db.nurse_label(c) for c in candidates)
        return twiml_reply(f"A few carers match '{name}': {opts}. Which one? Reply with the name and the last 3 digits of their number.")
    if not nurse:
        return twiml_reply(f"Couldn't find a carer named '{name}'.")

    facility = db.find_facility_by_name(facility_name) if facility_name else None
    if not facility:
        return twiml_reply("Which site is this shift at?")

    msg = adhoc_offer_message(nurse, facility, date, shift_type)
    db.create_adhoc_offer(
        nurse_id=nurse["id"], facility_id=facility["id"], facility_name=facility["name"],
        date=date, shift_type=shift_type, message=msg,
    )
    db.send_sms(nurse["phone"], msg)
    return twiml_reply(
        f"Texted {nurse['first_name']} about the {shift_type} shift at "
        f"{facility['name']} on {db.pretty_date(date)}. I'll let you know."
    )


# --- Duplicate shift review reply ---

def _delete_bubble_shift(bubble_shift_id: str) -> None:
    try:
        r = requests.delete(f"{API_BASE}/shift/{bubble_shift_id}",
                            headers=knightingale_api.headers(), timeout=15)
        r.raise_for_status()
    except Exception:
        logger.exception("Failed to delete Bubble shift %s", bubble_shift_id)


def _describe_review_side(shift: dict) -> str:
    nurse = db.get_nurse(shift["nurse_id"])
    name = ((nurse or {}).get("first_name") or "").strip() or f"nurse {shift['nurse_id']}"
    recurring = "recurring" if shift.get("recurring_template_id") else "one-off"
    return f"{name} ({recurring})"


def _hhmm_from_timestamp(ts: str) -> str:
    """Extract Melbourne-local 'HH:MM' from a timestamptz string. Supabase returns
    these in UTC, so converting is required or the text would show UTC times."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt.astimezone(ZoneInfo("Australia/Melbourne")).strftime("%H:%M")


def _send_next_duplicate_review() -> None:
    """Send the next queued duplicate review, if any. Called right after resolving
    one, so a whole backlog clears as a back-and-forth rather than waiting for the
    next cron run."""
    review = db.get_next_pending_duplicate_review()
    if not review:
        return
    shift_1 = db.get_shift(review["shift_1_id"])
    shift_2 = db.get_shift(review["shift_2_id"])
    if not (shift_1 and shift_2):
        db.resolve_duplicate_review(review["id"], review["shift_1_id"], review["shift_2_id"])
        return
    participant = db.get_participant(shift_1["participant_id"])
    pname = (participant or {}).get("name") or f"participant {shift_1['participant_id']}"
    body = (
        f"Duplicate shift for {pname} on {db.pretty_date(shift_1['date'])}, "
        f"{_hhmm_from_timestamp(shift_1['start_time'])}-"
        f"{_hhmm_from_timestamp(shift_1['end_time'])}.\n"
        f"1: {_describe_review_side(shift_1)}\n"
        f"2: {_describe_review_side(shift_2)}\n"
        f"Reply 1 or 2 to keep that one."
    )
    db.send_sms(ADMIN_PHONE, body)
    db.mark_duplicate_review_sent(review["id"])


def handle_duplicate_review_reply(body: str) -> Response | None:
    """A bare '1' or '2' from Paul, when a duplicate review is actually awaiting
    his answer. Returns None otherwise (caller falls through to normal handling) —
    this never fires on a '1'/'2' sent for any other reason, since it also
    requires a 'sent' review to exist."""
    choice = body.strip()
    if choice not in ("1", "2"):
        return None
    review = db.get_sent_duplicate_review()
    if not review:
        return None

    keep_id = review["shift_1_id"] if choice == "1" else review["shift_2_id"]
    delete_id = review["shift_2_id"] if choice == "1" else review["shift_1_id"]

    losing_shift = db.get_shift(delete_id)
    kept_shift = db.get_shift(keep_id)
    if losing_shift:
        if losing_shift.get("bubble_shift_id"):
            _delete_bubble_shift(losing_shift["bubble_shift_id"])
        # Stop the losing shift's weekly series, but NOT if the kept shift belongs
        # to that same template (same carer entered twice): that would stop the
        # series you chose to keep.
        losing_tid = losing_shift.get("recurring_template_id")
        kept_tid = (kept_shift or {}).get("recurring_template_id")
        if losing_tid and losing_tid != kept_tid:
            db.deactivate_recurring_template(losing_tid)
        db.delete_shift(delete_id)

    db.resolve_duplicate_review(review["id"], keep_id, delete_id)
    _send_next_duplicate_review()

    return twiml_reply(f"Got it, kept shift {choice} and removed the duplicate.")


def _too_late_reply(offer: dict) -> str:
    """Told to a nurse whose YES arrived after someone else claimed the shift."""
    name = offer.get("nurse_first_name") or "there"
    role = (offer.get("shift_requests") or {}).get("role") or "carer"
    return (f"Sorry {name}, I had another {role} reply and accept the shift. "
            f"Will do my best to get you on the next one!")


def handle_offer_reply(offer: dict, body: str) -> Response:
    """A nurse replying to a shift offer.

    Offers go out every ~40s, but people reply on their own schedule — a YES five
    minutes later is completely normal behaviour, and used to be met with 'that's
    already been sorted' even when the shift was still wide open. So a YES is honoured
    whenever the shift is unclaimed, regardless of whether this nurse's own offer
    window has closed; db.claim_shift settles ties atomically, first reply wins.
    """
    answer = _parse_yes_no(body)
    req = offer.get("shift_requests") or {}
    request_id = req.get("id") or offer.get("shift_request_id")

    if answer == "yes":
        if request_id and db.claim_shift(request_id, offer["nurse_id"], offer["id"]):
            db.skip_remaining_offers(request_id, except_offer_id=offer["id"])
            return twiml_reply("Great, thanks! You'll see it in the app shortly.")
        return twiml_reply(_too_late_reply(offer))

    if answer == "no":
        if offer.get("status") in ("offered", "alerted"):
            db.mark_offer(offer["id"], "declined", replied_at="now()")
        return twiml_reply("No worries, thanks for letting us know.")

    if offer.get("status") in ("offered", "alerted"):
        return twiml_reply("Sorry, I didn't catch that — reply YES or NO for the shift.")
    return None


def handle_late_nurse_reply(phone: str, body: str) -> Response | None:
    """A known nurse (has offer history) replying with no active offer right now, and
    this number isn't a recognised facility either. Their most recent offer is still
    worth honouring if that shift hasn't been claimed yet — see handle_offer_reply.
    Returns None if this phone has never received an SMS offer at all, or the reply
    isn't a yes/no (caller should fall through)."""
    latest = db.get_latest_offer_by_phone(phone)
    if not latest:
        return None
    return handle_offer_reply(latest, body)


def handle_adhoc_offer_reply(offer: dict, body: str) -> Response:
    """A nurse replying to a targeted single-nurse offer. Unlike the cascade, there's
    no shift to lose to someone else — just record the answer and tell Paul."""
    answer = _parse_yes_no(body)
    nurse_name = (offer.get("nurses") or {}).get("first_name") or "Carer"
    if answer not in ("yes", "no"):
        return twiml_reply("Sorry, I didn't catch that — reply YES or NO for the shift.")

    # Group offer: if another carer in the batch already got this shift, this YES is late.
    already_filled = False
    if answer == "yes" and offer.get("batch_id"):
        try:
            taken = (db.get_client().table("sms_adhoc_offers").select("id")
                     .eq("batch_id", offer["batch_id"]).neq("id", offer["id"])
                     .not_.is_("shift_created", "null").limit(1).execute().data)
            already_filled = bool(taken)
        except Exception:
            logger.exception("Could not check whether the batch shift was filled")

    status = "accepted" if answer == "yes" else "declined"
    db.mark_adhoc_offer(offer["id"], status, replied_at="now()")

    late_note = (" (this came in after I'd flagged no response)"
                 if offer.get("timeout_alerted") else "")

    if answer == "yes":
        # Create the shift in Bubble straight away, in the background (Bubble calls can
        # take longer than Twilio waits), then tell Paul it's confirmed and created.
        import threading

        def create():
            try:
                text = admin_agent.create_shift_for_offer(offer)
            except Exception as e:
                logger.exception("Auto shift create failed")
                text = (f"{nurse_name} confirmed the {offer['shift_type']} shift at "
                        f"{offer.get('facility_name') or 'the facility'} on "
                        f"{db.pretty_date(offer['date'])}, but I couldn't create it: {e}")
            try:
                db.send_sms(ADMIN_PHONE, text + late_note)
            except Exception:
                logger.exception("Failed to notify admin of auto shift create")

        threading.Thread(target=create, daemon=True).start()
        if already_filled:
            return twiml_reply("Thanks for replying. Sorry, that shift has just been "
                               "filled by someone else.")
        return twiml_reply("Great, thanks! Confirmed.")

    admin_text = (
        f"{nurse_name} {status} the {offer['shift_type']} shift at "
        f"{offer.get('facility_name') or 'the facility'} on "
        f"{db.pretty_date(offer['date'])}{late_note}."
    )
    try:
        db.send_sms(ADMIN_PHONE, admin_text)
    except Exception:
        logger.exception("Failed to notify admin of adhoc offer reply")

    if answer == "yes":
        return twiml_reply("Great, thanks! Confirmed.")
    return twiml_reply("No worries, thanks for letting us know.")


# --- Carer check-in / early check-out by text ---
# A carer texts for their check-in link, or that they need to check out early. Klarra asks the
# CarerTexts app (Vercel) for the link for that carer's shift and replies with it.
# Needs CARERTEXTS_SECRET (same value as KLARRA_SHARED_SECRET on the Vercel project).

CARERTEXTS_URL = os.environ.get("CARERTEXTS_URL", "https://carertexts.vercel.app").rstrip("/")
CARERTEXTS_SECRET = os.environ.get("CARERTEXTS_SECRET", "").strip()


def _carer_link_request(text: str) -> str | None:
    """Classify a carer's SMS: 'checkin', 'checkout', 'auto' (a greeting or vague message about
    their shift, e.g. "hi", "i'm here", "finished", "link please"), or None for anything else.
    Any failure counts as None."""
    if not text or len(text) > 300:
        return None
    try:
        client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        msg = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=8,
            messages=[{
                "role": "user",
                "content": (
                    "A care worker texted their employer's scheduling number around a shift. "
                    "Be liberal: if the message could plausibly be about checking in or out, say so. "
                    "Answer ONLY one word:\n"
                    "checkin = asking for a check-in link, or saying they have arrived, are "
                    "starting, or want to check in\n"
                    "checkout = asking for a check-out link, or saying they are finished, leaving, "
                    "need to leave or finish early, or want to check out\n"
                    "auto = a greeting or vague message with no other topic (hi, hello, link "
                    "please, help, are you there), where the best reply is whichever link fits "
                    "their shift\n"
                    "none = clearly about something else (running late, sick, pay, a question "
                    "about another matter)\n\n"
                    f"Message: \"{text}\""
                ),
            }],
        )
        answer = msg.content[0].text.strip().lower()
        for kind in ("checkin", "checkout", "auto"):
            if answer.startswith(kind):
                return kind
        return None
    except Exception:
        logger.exception("Carer link intent check failed")
        return None


def handle_carer_link_request(phone: str, body: str, allow_auto: bool = False) -> Response | None:
    """Reply with a check-in or check-out link when a carer asks for one. Returns None when
    the text is not that request (caller carries on with normal routing). A vague 'auto'
    message is only answered when allow_auto is set and the number matches a shift."""
    if not CARERTEXTS_SECRET or not phone:
        return None
    if _parse_yes_no(body):
        return None  # a bare yes/no is an offer reply, never a link request
    kind = _carer_link_request(body)
    if not kind or (kind == "auto" and not allow_auto):
        return None
    try:
        r = requests.post(
            f"{CARERTEXTS_URL}/api/carer-link",
            json={"phone": phone, "intent": kind},
            headers={"Authorization": f"Bearer {CARERTEXTS_SECRET}"},
            timeout=25,
        )
        r.raise_for_status()
        data = r.json() or {}
        if kind == "auto" and not data.get("found"):
            return None  # not a carer on a shift: normal routing
        message = data.get("message")
        if message:
            return twiml_reply(message)
    except Exception:
        logger.exception("Carer link request failed (%s)", kind)
        if kind == "auto":
            return None
    return twiml_reply("Sorry, I couldn't get your link just now. Please try again soon or call Paul.")


AGENT_DEADLINE_SECONDS = 11


def _run_with_deadline(fn, phone: str, body: str):
    """Run fn(phone, body). Twilio only waits ~15s for our reply, so if it isn't done in
    AGENT_DEADLINE_SECONDS, return (False, None) and let it finish in the background,
    texting its reply to the sender. Otherwise (True, result). Exceptions propagate."""
    import threading
    box = {"done": False, "late": False}
    lock = threading.Lock()

    def work():
        result, error = None, None
        try:
            result = fn(phone, body)
        except Exception as e:
            error = e
        with lock:
            box.update(done=True, result=result, error=error)
            late = box["late"]
        if late:
            if result:
                try:
                    db.send_sms(phone, result)
                except Exception:
                    logger.exception("Failed to text late agent reply")
            elif error:
                logger.error("Late agent run failed: %s", error)

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(AGENT_DEADLINE_SECONDS)
    with lock:
        if not box["done"]:
            box["late"] = True
            return False, None
    if box.get("error"):
        raise box["error"]
    return True, box.get("result")


@app.route("/helpdesk/email", methods=["POST"])
def helpdesk_email():
    """Postmark inbound webhook (Klarra server): Paul replying by email to a help desk
    question. Handled like his 'Q12 <answer>' text; what she did is emailed back to him."""
    secret = os.environ.get("HELPDESK_EMAIL_SECRET", "")
    if not secret or request.args.get("token") != secret:
        return Response("forbidden", status=403)
    m = request.get_json(silent=True) or {}
    from_email = (m.get("FromFull") or {}).get("Email") or m.get("From") or ""
    subject = m.get("Subject") or ""
    answer = helpdesk.reply_text(m.get("StrippedTextReply") or "", m.get("TextBody") or "")
    mailbox_hash = m.get("MailboxHash") or ""
    logger.info("Help desk email from %s: %s", from_email, subject)

    def work():
        try:
            result = public_helpdesk.handle_email_reply(from_email, mailbox_hash, subject, answer)
            if result is None:
                result = helpdesk.handle_email_reply(from_email, mailbox_hash, subject, answer)
        except Exception:
            logger.exception("Help desk email reply failed")
            result = "Something went wrong handling that reply. Text me Q# + your answer instead."
        if result:
            try:
                helpdesk.send_email(helpdesk.paul_email(),
                                    subject if subject.lower().startswith("re:") else f"Re: {subject}",
                                    result)
            except Exception:
                logger.exception("Help desk confirmation email failed")

    threading.Thread(target=work, daemon=True).start()
    return Response("ok", status=200)


UNKNOWN_SENDER_REPLY = public_helpdesk.FIRST_REPLY

VOICEMAIL_SCRIPT = (
    "Hi, you've reached Klarra at Knightingale. I'm unable to take your call right now. "
    "Please email me at klarra at knightingale dot com dot au, "
    "and cc care at knightingale dot com dot au, "
    "and I'll get back to you as soon as possible. Thank you."
)


@app.route("/voice", methods=["GET", "POST"])
def voice():
    """Inbound calls: play a voicemail-style message, then hang up."""
    from xml.sax.saxutils import escape
    say = f'<Say voice="Polly.Olivia-Neural" language="en-AU">{escape(VOICEMAIL_SCRIPT)}</Say>'
    body = (f'<?xml version="1.0" encoding="UTF-8"?><Response><Pause length="1"/>'
            f'{say}<Hangup/></Response>')
    return Response(body, mimetype="text/xml")


@app.route("/sms", methods=["POST"])
def sms():
    from_number = request.form.get("From")
    body = request.form.get("Body", "")
    logger.info("SMS from %s: %s", from_number, body)

    # A carer mid-way through a participant questionnaire: their reply is an answer.
    # Inert unless this number has a questionnaire In Progress.
    try:
        q_reply = questionnaire_sms.handle_inbound(from_number, body)
        if q_reply:
            return twiml_reply(q_reply)
    except Exception:
        logger.exception("Questionnaire SMS handling failed, continuing normal routing")

    # A carer answering a roster check ("you're rostered on Christmas Day, is that ok?").
    # Inert unless this number has a check waiting for a reply.
    if not _is_admin_number(from_number):
        try:
            rc_reply = roster_check.handle_reply(from_number, body)
            if rc_reply:
                return twiml_reply(rc_reply)
        except Exception:
            logger.exception("Roster check reply handling failed, continuing normal routing")

    # Courtesy: a bare thank-you gets a friendly reply, no shift parsing.
    if body.strip().lower().strip("!.") in ("thanks", "thank you", "ta", "cheers", "thankyou"):
        return twiml_reply(random.choice(
            ["No problem.", "My pleasure.", "Easy.", "No worries.", "Anytime.", "All good."]
        ))

    if _is_admin_number(from_number):
        # A pending duplicate-shift review takes absolute priority on his number —
        # narrowest possible match (bare 1/2 AND a review actually awaiting reply).
        dup_response = handle_duplicate_review_reply(body)
        if dup_response is not None:
            return dup_response

        # "done" closes the reminder Klarra is following up on.
        try:
            done_reply = reminders.mark_done(from_number, body)
            if done_reply:
                return twiml_reply(done_reply)
        except Exception:
            logger.exception("Reminder done handling failed")

        # A cover request waiting on him: "C3F9A Amy, Ben" or "C3F9A me".
        try:
            cover_reply = carer_shift_change.handle_paul_cover_reply(body)
            if cover_reply:
                return twiml_reply(cover_reply)
        except Exception:
            logger.exception("Cover reply handling failed, continuing normal routing")

        # Help desk: Paul answering a carer's question ("Q12 <answer>"), or testing
        # the help desk himself ("? what's the uniform").
        try:
            public_answer = public_helpdesk.handle_paul_answer(body)
            if public_answer:
                return twiml_reply(public_answer)
        except Exception:
            logger.exception("Public help desk (admin side) failed, continuing normal routing")
        try:
            hd_answer = helpdesk.handle_paul_answer(body)
            if hd_answer:
                return twiml_reply(hd_answer)
            if body.strip().startswith("?") and body.strip().lstrip("?").strip():
                hd_reply = helpdesk.start_carer_text(
                    from_number, body.strip().lstrip("?").strip(),
                    carer={"id": None, "first_name": "Paul", "last_name": ""}, test=True,
                )
                if hd_reply is not None:
                    return twiml_reply(hd_reply or "(No reply: that reads as an acknowledgement.)")
        except Exception:
            logger.exception("Help desk (admin side) failed, continuing normal routing")

        # A bare YES/NO while an offer is waiting on this number is a nurse-style
        # reply (dev stand-in), not a command: skip the agent.
        bare_reply = _parse_yes_no(body) and (
            db.get_active_offer_by_phone(from_number)
            or db.get_active_adhoc_offer_by_phone(from_number)
        )
        if not bare_reply:
            # A plain "OK" with an approval pending is the approval, not a command.
            if db.get_pending_admin_approval() and re.fullmatch(r"\s*ok(ay)?[!. ]*", body.lower()):
                return handle_admin_reply(body)
            try:
                done, agent_reply = _run_with_deadline(admin_agent.run, from_number, body)
                if not done:
                    # Still working (lookups): the answer will be texted when ready.
                    return Response('<?xml version="1.0" encoding="UTF-8"?><Response></Response>',
                                    mimetype="text/xml")
                if agent_reply:
                    return twiml_reply(agent_reply)
                # None: not an admin request, continue normal routing below.
            except Exception:
                logger.exception("Admin agent failed, using fixed command parser")
                cmd = parse_admin_command(body)
                if cmd.get("type") == "availability":
                    return handle_availability_query(cmd)
                if cmd.get("type") == "text_nurse":
                    return handle_text_nurse_command(cmd)

        # Paul confirming a pending shift approval — checked before facility/offer
        # routing, since his number is also the Collins callback number (and, in
        # dev/test setups, may also match a stand-in nurse record).
        admin_response = handle_admin_reply(body)
        if admin_response is not None:
            return admin_response

    # A carer asking to check out early gets a check-out link. Admin and facility numbers
    # are skipped so their own flows are never touched.
    if not _is_admin_number(from_number) and not db.facility_by_phone(from_number):
        early_response = handle_carer_link_request(from_number, body)
        if early_response is not None:
            return early_response

    # An ACTIVE cascade offer on this number wins over facility identity — see the
    # module docstring for why this ordering matters.
    active_offer = db.get_active_offer_by_phone(from_number)
    if active_offer:
        offer_response = handle_offer_reply(active_offer, body)
        if offer_response is not None:
            return offer_response

    # Same priority for an active ad hoc single-nurse offer.
    active_adhoc = db.get_active_adhoc_offer_by_phone(from_number)
    if active_adhoc:
        return handle_adhoc_offer_reply(active_adhoc, body)

    # A carer answering a cover offer (another carer couldn't do the shift).
    try:
        cover = carer_shift_change.active_offer(from_number)
        if cover:
            cover_reply = carer_shift_change.handle_offer_reply(cover, body)
            if cover_reply:
                return twiml_reply(cover_reply)
    except Exception:
        logger.exception("Cover offer reply failed, continuing normal routing")

    # A carer answering "would you still like to work?" (carer_checkin.py). Checked before
    # late-offer replies, so their YES isn't mistaken for an old shift offer.
    if not _is_admin_number(from_number):
        try:
            checkin_reply = carer_checkin.handle_reply(from_number, body)
            if checkin_reply:
                return twiml_reply(checkin_reply)
        except Exception:
            logger.exception("Check-in reply handling failed, continuing normal routing")

    facility = db.facility_by_phone(from_number)

    if not facility:
        # Not a facility, no active offer — could still be a nurse replying late.
        late_response = handle_late_nurse_reply(from_number, body)
        if late_response is not None:
            return late_response

    # Dev: only treat the sender as a stand-in facility if explicitly testing the
    # shift flow. Otherwise an unknown number falls through to the afterhours chat.
    if not facility and db.DEV and os.environ.get("KLARRA_DEV_AS_FACILITY") == "1":
        facility = db.first_facility()
        logger.info("[DEV] unknown SMS sender -> stand-in facility %s",
                    facility["slug"] if facility else None)

    if not facility and not _is_admin_number(from_number):
        # A carer moving one of their shifts, or asking for cover.
        try:
            shift_carer = helpdesk.carer_for(from_number)
            if shift_carer and carer_shift_change.wants(from_number, body):
                shift_reply = carer_shift_change.start(from_number, body, shift_carer)
                if shift_reply == "":
                    return Response('<?xml version="1.0" encoding="UTF-8"?><Response></Response>',
                                    mimetype="text/xml")
                if shift_reply:
                    return twiml_reply(shift_reply)
        except Exception:
            logger.exception("Carer shift change failed, continuing normal routing")

    if not facility:
        # A carer texting anything vague (e.g. "hi") gets whichever link fits their shift.
        auto_response = handle_carer_link_request(from_number, body, allow_auto=True)
        if auto_response is not None:
            return auto_response
        # Any other text from a known carer goes to the help desk: answered from saved
        # answers, or escalated to Paul as a Q-numbered question.
        try:
            hd_reply = helpdesk.start_carer_text(from_number, body)
            if hd_reply == "":
                return Response('<?xml version="1.0" encoding="UTF-8"?><Response></Response>',
                                mimetype="text/xml")
            if hd_reply:
                return twiml_reply(hd_reply)
        except Exception:
            logger.exception("Help desk failed, continuing normal routing")
        # Unknown number (e.g. a prospective client): first text gets the email redirect,
        # later ones go to the public help desk (its own answer bank, never the carers').
        try:
            public_reply = public_helpdesk.start_text(from_number, body)
        except Exception:
            logger.exception("Public help desk failed, sending redirect")
            public_reply = UNKNOWN_SENDER_REPLY
        if not public_reply:
            return Response('<?xml version="1.0" encoding="UTF-8"?><Response></Response>',
                            mimetype="text/xml")
        return twiml_reply(public_reply)

    callback = from_number
    if db.DEV and from_number not in db.dev_testers():
        callback = os.environ.get("KLARRA_DEV_PHONE", from_number)

    return _handle_facility_text(body, facility, from_number, callback)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
