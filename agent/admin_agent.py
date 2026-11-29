"""
Admin agent: lets Paul talk to Klarra in plain language by SMS.

Replaces the fixed three-command parser for Paul's number. Claude is given a small
set of tools and decides what to call, so Paul never has to follow a script:

  check_availability   who is free (any role, any/all blocks, any date)
  check_nurse          is one named carer free
  offer_shift          text one OR MORE named carers to ask if they can work a shift
  check_replies        who has said yes / no / nothing yet
  create_shift         create a facility shift in Bubble (and Supabase) for a named carer
  create_ndis_shift    create an NDIS shift (participant + NDIS Pricing item)
  find_shifts          look up shifts in the Knightingale app by carer/participant and date
  edit_shift           move a shift to another day and/or change its times (Knightingale app)
  create_event         add an event (appointment) for a participant (Knightingale app)
  set_reminder         schedule a reminder text to Paul (reminders.py)
  list_reminders       show upcoming reminders
  cancel_reminder      cancel one
  query_database       read-only SQL over every Supabase table (klarra_data.py), for
                       any question about carers, shifts, participants and so on
  message_carer        pass Paul's message to one or more carers, in Klarra's voice
                       (helpdesk.relay_to_carer); their replies come back through the
                       help desk for Paul to approve
  not_an_admin_request hand the message back to the normal routing

Conversation memory: the last few turns are kept per phone in admin_threads for
THREAD_MINUTES, so "Which Maria?" -> "Maria Santos" works.

Group offers share a batch_id on sms_adhoc_offers. When every carer in a batch has
replied, sms_webhook texts Paul a one-line summary via batch_summary().

KLARRA_MODE is respected: send_sms already redirects in dev and blocks nurses in mid.
In mid, offer_shift refuses outright so Klarra never claims to have texted someone
she didn't.
"""

import os
import json
import uuid
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import anthropic
import requests

import db
import reminders
import helpdesk
import klarra_data

logger = logging.getLogger("knightingale-admin-agent")

MODEL = "claude-sonnet-4-6"
ROLES = ["RN", "EN", "PCA", "DSW"]
BLOCKS = ["Morning", "Afternoon", "Night"]
MAX_STEPS = 14
THREAD_MINUTES = 30
MAX_HISTORY = 10  # messages kept per thread (user + assistant)


def _now_melb() -> datetime:
    return datetime.now(ZoneInfo("Australia/Melbourne"))


def _system() -> str:
    now = _now_melb()
    return (
        "You are Klarra, the scheduling assistant for Knightingale, a Melbourne aged "
        "care and NDIS staffing agency. You are texting with Paul, the director. "
        f"Today is {now.strftime('%A %d %B %Y')} ({now.strftime('%Y-%m-%d')}), "
        "Australia/Melbourne time. Resolve words like tomorrow, Friday, next Tuesday "
        "to a YYYY-MM-DD date yourself.\n\n"
        "You can only act by calling tools in this reply. Once you send text without a "
        "tool call, you stop and cannot do anything later, so never reply with what you "
        "are about to do ('I'll create them now', 'let me kick them off'). Call the tools "
        "first, then reply with what actually happened. For several shifts, call "
        "create_shift once per shift, all in the same step.\n\n"
        "Reply as an SMS: plain text, short, no markdown, never use em dashes. Paul "
        "writes casually, so interpret loosely. Never invent names or availability, "
        "always use the tools.\n\n"
        "Roles: RN, EN, PCA, DSW (\"EN's\" means EN). When Paul says \"nurse\" or "
        "\"nurses\" without saying RN, he means EN: look for ENs, never RNs. Only use RN "
        "when he says RN or registered nurse. Shift blocks: AM or morning = "
        "Morning, PM or arvo or afternoon = Afternoon, NS or night or overnight = "
        "Night.\n\n"
        "What you can do:\n"
        "1. Say who is available (check_availability). If Paul gives no role, check "
        "all roles. If he gives no block, check all blocks and show each person's "
        "blocks. check_availability returns reply_text already formatted: send "
        "reply_text exactly as given, nothing added or removed. Questions about "
        "availability never send any texts.\n"
        "2. Say whether one named carer is available (check_nurse).\n"
        "2a. FIND A CARER (fill_shift). When Paul asks you to find, fill, cover or get "
        "someone for a shift, for example 'find me an EN for Port Melbourne PM tomorrow' "
        "or 'I need a PCA Friday morning at Williamstown', do NOT list who is free and "
        "do NOT ask whether to text them. Call fill_shift straight away: it texts every "
        "available carer of that role approved for the site, and the first YES gets the "
        "shift (created in Bubble automatically, Paul is told). You need role, site, "
        "date and block. If any of those is missing, ask for just that, one short "
        "question. After it succeeds, reply with one short line: how many carers were "
        "texted and that you'll tell him as soon as someone says yes. If it texted "
        "nobody, say so plainly and why.\n"
        "3. Text one or more named carers to ask if they can work a shift "
        "(offer_shift). You need the carer names, the site, the date and the block. "
        "If something is missing, ask for just that, one question. Texts are real, "
        "so only call offer_shift when Paul clearly asked you to text or ask carers.\n"
        "4. Report replies (check_replies) when Paul asks who has answered.\n"
        "If a name matches several carers, ask Paul which one, listing each with their phone "
        "number, then use the name plus the last 3 digits of the phone number he picks "
        "(e.g. 'Maria Garcia 321'). If a tool returns an error, "
        "tell Paul plainly what went wrong.\n"
        "When a carer replies YES, the shift is created in Bubble automatically and Paul "
        "is told, so don't create it again yourself. For Williamstown, pass shift_code if "
        "Paul named one.\n"
        "After offer_shift succeeds, confirm briefly who was texted and that you will "
        "tell him as replies come in.\n"
        "5. Create a shift in Bubble for a named carer (create_shift). Needs carer, "
        "site, date and block. Only call it when Paul clearly asks you to create or "
        "book the shift. Williamstown has several codes: D6, D7, D9 are Morning, A2 "
        "and A3 are Afternoon, Night has one. If the tool says a choice is needed, "
        "ask Paul which code, one question. When create_shift succeeds, send "
        "reply_text exactly as given. Facility shifts only use the standard times "
        "for each site, not custom times.\n"
        "6. Create an NDIS shift for a named carer and a named participant "
        "(create_ndis_shift). Needs carer, participant, date, start time and end time "
        "(24 hour HH:MM, any times). It also needs item_prefix (01 self-care or 04 "
        "community access) and day_kind (daytime, evening, night, saturday, sunday or "
        "public_holiday). ALWAYS ask Paul for the item prefix and the time of day "
        "unless he has stated them, for example 'shift is 04 daytime', 'shift is 01 "
        "evening', 'shift is 04 sunday', 'shift is 01 night'. Ask for both in one "
        "short question. Daytime is 0600 to 2000, evening 2000 to 2400, night 2400 to "
        "0600. Never guess them. When it succeeds, send reply_text exactly as given. "
        "DSW carers work NDIS shifts. A named site means a facility shift (5), a "
        "named participant means an NDIS shift (6).\n"
        "7. Personal reminders for Paul (set_reminder, list_reminders, "
        "cancel_reminder). When Paul asks to be reminded or texted about something "
        "at or before a time, work out the exact Melbourne time to send it yourself "
        "(for example a call Wed 21 at 9am with 'text me 20 mins before' means "
        "remind_at 08:40 on that Wednesday) and write a short reminder message such "
        "as 'Call with Jane Doe at 9am'. If he gives no lead time, remind him at the "
        "time itself. If the date or time is unclear, ask one short question. To "
        "cancel, call list_reminders first to find the right id. Send reply_text "
        "exactly as given.\n"
        "8. Pass a message to one or more carers (message_carer), for example 'tell "
        "Kelly her uniform arrives Monday' or 'text Sam and Jo: can you do your progress "
        "notes tonight'. Only when Paul clearly asks you to tell, text, message or let a "
        "carer know something that is not a shift offer (shift offers use offer_shift). "
        "Pass his message in full; you will reword it as the text. After it succeeds, "
        "confirm briefly who you texted and say you'll check their reply with him.\n"
        "9. Answer any other question about the business (carers, shifts, rosters, "
        "participants, offers, progress notes, hours, who worked where) by looking it up "
        "with query_database. It is read-only. Look things up rather than guessing, keep "
        "queries small, and reply with just the answer.\n"
        "10. When Paul asks how you're going, how accurate you are, or your stats, "
        "query helpdesk_topics and reply with one short line per topic that has activity "
        "(mode, approval % and how many reviewed, current streak out of threshold), best "
        "first, plus anything waiting on him.\n"
        "11. Topic handover (set_topic_mode). Carer help desk topics: shifts and roster, "
        "shift changes, sick or late, pay and timesheets, check-in and the app, "
        "participant care, incidents and safety, policies, training, other. Modes: "
        "review (you check every reply with Paul), auto (you answer confident, "
        "non-sensitive ones yourself and FYI him), never_auto (always check with him). "
        "Use it when Paul says things like 'handle pay questions yourself' (auto), "
        "'check sick or late with me' (review), or 'never answer training on your own' "
        "(never_auto). Topics switch to auto by themselves after 20 approvals in a row.\n"
        "12. Change a shift (find_shifts then edit_shift). When Paul says a shift moves "
        "to another day or its times change, for example 'Johanna wants Nesisa Friday "
        "27th instead of Thursday 26th, start at 9.30', call find_shifts with the carer "
        "and/or participant and the CURRENT date to get the shift id. If exactly one "
        "shift matches, call edit_shift once with every change together (new day, new "
        "start, new end). If several match, ask Paul which one, one short question. If "
        "Paul gives only a new start time, keep the shift the same length: move the end "
        "by the same amount. Only change what Paul asked for. Never use query_database "
        "to find shift ids for edit_shift.\n"
        "13. Add an event (appointment) for a participant (create_event), for example "
        "'she has an appointment at Westview Medical Centre at 10:10 on Friday'. Needs "
        "participant, date, time (24 hour HH:MM) and details such as 'Appointment at "
        "Westview Medical Centre'; put the place in where. A single text can need "
        "several actions (move the shift AND add the event): do all of them in this "
        "reply, then send one short SMS saying what changed, e.g. 'Done. Nesisa and "
        "Johanna moved to Fri 27 Nov, 09:30 to 12:30. Event added: Westview Medical "
        "Centre Fri 10:10.' Include any warnings the tools return.\n"
        "If the message is not addressed to you as an assistant, for example a "
        "facility style request to fill a shift through the normal system such as "
        "'EN morning shift tomorrow at Port Melbourne' stated as a need rather than a "
        "question about who is free, call not_an_admin_request."
    ) + klarra_data.schema_prompt()


TOOLS = [
    klarra_data.TOOL,
    {
        "name": "check_availability",
        "description": (
            "List carers who are free on a date. Optional role (RN/EN/PCA/DSW) and "
            "optional shift block. Omit role to check all roles, omit shift_type to "
            "check all blocks. Excludes anyone already rostered that day. Not "
            "facility-specific."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "role": {"type": "string", "enum": ROLES},
                "shift_type": {"type": "string", "enum": BLOCKS},
            },
            "required": ["date"],
        },
    },
    {
        "name": "check_nurse",
        "description": "Check which blocks one named carer is free on a date.",
        "input_schema": {
            "type": "object",
            "properties": {
                "nurse_name": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["nurse_name", "date"],
        },
    },
    {
        "name": "offer_shift",
        "description": (
            "Text one or more named carers asking if they can work a shift. Sends "
            "real SMS. Their YES/NO replies are tracked and reported to Paul. Sends "
            "nothing if any name is ambiguous or unknown."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "nurse_names": {"type": "array", "items": {"type": "string"}},
                "facility": {"type": "string", "description": "Site name as Paul said it"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "shift_type": {"type": "string", "enum": BLOCKS},
                "shift_code": {"type": "string", "description": (
                    "Williamstown only, if Paul named one (D6, D7, D9, A2, A3). Used when "
                    "the shift is created after the carer says yes.")},
            },
            "required": ["nurse_names", "facility", "date", "shift_type"],
        },
    },
    {
        "name": "fill_shift",
        "description": (
            "Find a carer for a shift. Texts EVERY available carer of that role who is "
            "approved for the site, all at once. The first YES gets the shift and it is "
            "created in Bubble automatically. Sends real SMS. Use this whenever Paul asks "
            "you to find, fill, cover or get a carer for a shift without naming who."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "enum": ROLES},
                "facility": {"type": "string", "description": "Site name as Paul said it"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "shift_type": {"type": "string", "enum": BLOCKS},
                "shift_code": {"type": "string", "description": (
                    "Williamstown only, if Paul named one (D6, D7, D9, A2, A3).")},
            },
            "required": ["role", "facility", "date", "shift_type"],
        },
    },
    {
        "name": "create_shift",
        "description": (
            "Create a shift in Bubble (visible to carers in the app) for one named "
            "carer at a site, using that site's standard times. Writes real data. "
            "Refuses if the carer already has a shift that day."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "nurse_name": {"type": "string"},
                "facility": {"type": "string", "description": "Site name as Paul said it"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "shift_type": {"type": "string", "enum": BLOCKS},
                "shift_code": {
                    "type": "string",
                    "description": "Williamstown only: D6, D7, D9, A2 or A3",
                },
            },
            "required": ["nurse_name", "facility", "date", "shift_type"],
        },
    },
    {
        "name": "create_ndis_shift",
        "description": (
            "Create an NDIS shift in Bubble for one named carer and one named "
            "participant, priced from the NDIS Pricing table. No unpaid break is "
            "deducted. Writes real data. Only call once item_prefix and day_kind are "
            "known."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "nurse_name": {"type": "string"},
                "participant": {"type": "string", "description": "Participant name as Paul said it"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "start_time": {"type": "string", "description": "24 hour HH:MM"},
                "end_time": {"type": "string", "description": "24 hour HH:MM"},
                "item_prefix": {"type": "string", "enum": ["01", "04"]},
                "day_kind": {
                    "type": "string",
                    "enum": ["daytime", "evening", "night", "saturday", "sunday", "public_holiday"],
                },
            },
            "required": ["nurse_name", "participant", "date", "start_time",
                         "end_time", "item_prefix", "day_kind"],
        },
    },
    {
        "name": "check_replies",
        "description": (
            "Show the status (accepted / declined / waiting) of shift offers texted "
            "to carers. Optionally filter by shift date. Defaults to recent offers."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"date": {"type": "string", "description": "YYYY-MM-DD"}},
        },
    },
    {
        "name": "set_reminder",
        "description": (
            "Schedule a reminder text to Paul. remind_at is when the text should be "
            "sent, already adjusted for any lead time he asked for."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "remind_at": {"type": "string", "description": "YYYY-MM-DD HH:MM, 24 hour, Melbourne time"},
                "message": {"type": "string", "description": "Short reminder text, e.g. 'Call with Jane Doe at 9am'"},
            },
            "required": ["remind_at", "message"],
        },
    },
    {
        "name": "list_reminders",
        "description": "List Paul's upcoming (not yet sent) reminders with their ids.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "cancel_reminder",
        "description": "Cancel one pending reminder by id (get the id from list_reminders).",
        "input_schema": {
            "type": "object",
            "properties": {"reminder_id": {"type": "string"}},
            "required": ["reminder_id"],
        },
    },
    {
        "name": "set_topic_mode",
        "description": "Set how Klarra handles one help desk topic: review, auto or never_auto.",
        "input_schema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "enum": list(helpdesk.TOPICS)},
                "mode": {"type": "string", "enum": list(helpdesk.MODES)},
            },
            "required": ["topic", "mode"],
        },
    },
    {
        "name": "message_carer",
        "description": (
            "Text one or more named carers a message from Paul (not a shift offer). "
            "Sends real SMS in Klarra's voice. Sends nothing if any name is ambiguous "
            "or unknown."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "nurse_names": {"type": "array", "items": {"type": "string"}},
                "message": {"type": "string", "description": "What Paul wants them told, in full"},
            },
            "required": ["nurse_names", "message"],
        },
    },
    {
        "name": "find_shifts",
        "description": (
            "Look up shifts in the Knightingale app for a carer and/or participant on a "
            "date (or from..to). Returns each shift's id, day, start, end, carer, "
            "participant, site and whether it is cancelled or checked in. Read only."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "carer": {"type": "string", "description": "Carer name as Paul said it"},
                "participant": {"type": "string", "description": "Participant name as Paul said it"},
                "from_date": {"type": "string", "description": "YYYY-MM-DD"},
                "to_date": {"type": "string", "description": "YYYY-MM-DD, optional (defaults to from_date)"},
            },
            "required": ["from_date"],
        },
    },
    {
        "name": "edit_shift",
        "description": (
            "Change one shift in the Knightingale app: move it to another day and/or "
            "change its start and end times. Anything left out stays the same. Pay and "
            "price are recalculated. Writes real data. Get the id from find_shifts."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "shift_id": {"type": "string"},
                "date": {"type": "string", "description": "New date YYYY-MM-DD, if it moves"},
                "start_time": {"type": "string", "description": "New start, 24 hour HH:MM"},
                "end_time": {"type": "string", "description": "New end, 24 hour HH:MM"},
            },
            "required": ["shift_id"],
        },
    },
    {
        "name": "create_event",
        "description": (
            "Add an event (appointment) for a participant in the Knightingale app. "
            "Carers on that day see it on the shift. Writes real data."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "participant": {"type": "string", "description": "Participant name as Paul said it"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "time": {"type": "string", "description": "24 hour HH:MM"},
                "details": {"type": "string", "description": "What it is, e.g. 'Appointment at Westview Medical Centre'"},
                "where": {"type": "string", "description": "Place or address, if given"},
            },
            "required": ["participant", "date", "time", "details"],
        },
    },
    {
        "name": "not_an_admin_request",
        "description": (
            "Call this if the message is not a request for you to do something here "
            "and should be handled by the normal shift-request routing instead."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
]


# --- helpers ---------------------------------------------------------------

def _valid_date(d) -> bool:
    try:
        datetime.strptime(str(d), "%Y-%m-%d")
        return True
    except Exception:
        return False


def _resolve_nurse(name: str) -> tuple[dict | None, dict | None]:
    """Return (nurse, None) on a confident match, else (None, error_dict)."""
    nurse, candidates = db.find_nurse_by_name(name)
    if candidates:
        return None, {
            "name": name,
            "problem": "ambiguous",
            "matches": [db.nurse_label(c) for c in candidates],
            "hint": ("Ask Paul which one, listing each match with its phone number. When he "
                     "answers, call again using the name plus the last 3 digits of that "
                     "carer's phone number, e.g. 'Maria Garcia 321'."),
        }
    if not nurse:
        return None, {"name": name, "problem": "not_found"}
    return nurse, None


def offer_message(nurse: dict, facility: dict, date: str, shift_type: str) -> str:
    return (
        f"Hi {nurse['first_name']}, I've got a shift at {facility['name']} "
        f"on {db.short_date(date)} ({shift_type}). Reply YES if you'd like it or "
        f"NO to pass. Thanks"
    )


# --- tools -----------------------------------------------------------------

BLOCK_LABEL = {"Morning": "AM", "Afternoon": "PM", "Night": "NS"}


def _format_availability(by_role: dict, blocks: list) -> str:
    """AM:/PM:/NS: sections, one '- name' line per carer. First names only, with a
    last initial added when two different carers share a first name. A role heading
    is added only when more than one role is shown."""
    everyone = {}
    for people in by_role.values():
        for p in people:
            everyone[(p["first_name"], p["last_name"])] = p
    first_counts = {}
    for first, _last in everyone:
        first_counts[first] = first_counts.get(first, 0) + 1

    def display(p):
        first = p["first_name"]
        if first_counts.get(first, 0) > 1 and p.get("last_name"):
            return f"{first} {p['last_name'][0]}."
        return first

    sections = []
    for role, people in by_role.items():
        lines = []
        for b in blocks:
            names = sorted(display(p) for p in people if b in p["blocks"])
            lines.append(f"{BLOCK_LABEL[b]}:")
            lines.extend(f"- {n}" for n in (names or ["none"]))
            lines.append("")
        text = "\n".join(lines).strip()
        sections.append(f"{role}\n{text}" if len(by_role) > 1 else text)
    return "\n\n".join(sections)


def tool_check_availability(date, role=None, shift_type=None, **_):
    if not _valid_date(date):
        return {"error": "bad date"}
    roles = [role.upper()] if role else ROLES
    blocks = [shift_type] if shift_type else BLOCKS
    if any(r not in ROLES for r in roles) or any(b not in BLOCKS for b in blocks):
        return {"error": "bad role or shift_type"}
    out = {}
    for r in roles:
        people = {}
        for b in blocks:
            for n in db.get_available_nurses(date, b, r):
                p = people.setdefault(n["nurse_id"], {
                    "first_name": n["first_name"],
                    "last_name": n["last_name"],
                    "blocks": [],
                })
                p["blocks"].append(b)
        out[r] = list(people.values())
    return {"date": date, "reply_text": _format_availability(out, blocks)}


def _nurse_blocks(nurse_id: int, date: str) -> list[str]:
    """Blocks this carer is free for on a date: pending availability rows, and none
    at all if they already have any shift that day. Kept here so the agent does not
    depend on a db.py helper."""
    client = db.get_client()
    avail = (client.table("availability").select("shift_type")
             .eq("nurse_id", nurse_id).eq("date", date).eq("status", "pending")
             .execute().data or [])
    blocks = [r["shift_type"] for r in avail]
    if not blocks:
        return []
    clash = (client.table("shifts").select("id")
             .eq("nurse_id", nurse_id).eq("date", date).limit(1).execute().data)
    return [] if clash else blocks


def tool_check_nurse(nurse_name, date, **_):
    if not _valid_date(date):
        return {"error": "bad date"}
    nurse, err = _resolve_nurse(nurse_name)
    if err:
        return err
    blocks = _nurse_blocks(nurse["id"], date)
    return {"carer": f"{nurse['first_name']} {nurse['last_name']}",
            "date": date, "available_blocks": blocks}


def tool_offer_shift(nurse_names, facility, date, shift_type, shift_code=None, **_):
    if not db.OFFERS_ENABLED:
        return {"error": "Shift offers are turned off, so no carers were texted. Nothing sent."}
    if db.MID:
        return {"error": "KLARRA_MODE is mid, so carers cannot be contacted. Nothing sent."}
    if not _valid_date(date) or shift_type not in BLOCKS:
        return {"error": "bad date or shift_type"}
    if not nurse_names:
        return {"error": "no carers named"}

    fac = db.find_facility_by_name(facility)
    if not fac:
        return {"error": f"could not match a site called '{facility}'"}

    # Resolve everyone first so a single bad name sends nothing at all.
    resolved, problems = [], []
    for name in nurse_names:
        nurse, err = _resolve_nurse(name)
        if err:
            problems.append(err)
        else:
            resolved.append(nurse)
    if problems:
        return {"error": "fix these names first, nothing was sent", "problems": problems}

    return _send_offers(resolved, fac, date, shift_type, shift_code)


def _send_offers(nurses: list, fac: dict, date: str, shift_type: str, shift_code=None) -> dict:
    """Text each carer the offer as one batch (first YES gets the shift)."""
    client = db.get_client()
    batch_id = str(uuid.uuid4())
    sent, skipped, failed = [], [], []
    seen = set()

    for nurse in nurses:
        if nurse["id"] in seen:
            continue
        seen.add(nurse["id"])

        # Don't double-text a carer who already has this exact offer open.
        open_offer = (
            client.table("sms_adhoc_offers").select("id")
            .eq("nurse_id", nurse["id"]).eq("date", date)
            .eq("shift_type", shift_type).eq("status", "offered")
            .limit(1).execute()
        )
        if open_offer.data:
            skipped.append(nurse["first_name"])
            continue

        msg = offer_message(nurse, fac, date, shift_type)
        row = client.table("sms_adhoc_offers").insert({
            "nurse_id": nurse["id"],
            "facility_id": fac["id"],
            "facility_name": fac["name"],
            "date": date,
            "shift_type": shift_type,
            "message": msg,
            "status": "offered",
            "offered_at": "now()",
            "batch_id": batch_id,
            "shift_code": (shift_code or "").strip().upper() or None,
        }).execute()
        offer_id = row.data[0]["id"]
        try:
            db.send_sms(nurse["phone"], msg)
            sent.append(nurse["first_name"])
        except Exception:
            logger.exception("Failed to text %s", nurse["first_name"])
            db.mark_adhoc_offer(offer_id, "failed")
            failed.append(nurse["first_name"])

    return {
        "site": fac["name"], "date": date, "shift_type": shift_type,
        "texted": sent, "already_asked_and_waiting": skipped, "text_failed": failed,
    }


def tool_fill_shift(role, facility, date, shift_type, shift_code=None, **_):
    """Paul asked Klarra to find a carer: text every available, approved carer of that
    role at once. The first YES gets the shift (create_shift_for_offer)."""
    if not db.OFFERS_ENABLED:
        return {"error": "Shift offers are turned off, so no carers were texted. Nothing sent."}
    if db.MID:
        return {"error": "KLARRA_MODE is mid, so carers cannot be contacted. Nothing sent."}
    role = str(role or "").upper()
    if role not in ROLES:
        return {"error": "bad role"}
    if not _valid_date(date) or shift_type not in BLOCKS:
        return {"error": "bad date or shift_type"}
    if datetime.strptime(date, "%Y-%m-%d").date() < _now_melb().date():
        return {"error": "that date is in the past, nothing sent"}
    fac = db.find_facility_by_name(facility)
    if not fac:
        return {"error": f"could not match a site called '{facility}'"}

    pool = db.get_candidate_pool(fac["slug"], date, shift_type, role)
    nurses = []
    for c in pool:
        nid = c.get("nurse_id")
        if not nid:
            continue
        # Same rule as check_availability: anyone already rostered that day is out.
        if not db.DEV and shift_type not in _nurse_blocks(nid, date):
            continue
        nurse = db.get_nurse(nid)
        if nurse and nurse.get("phone"):
            nurses.append(nurse)
    if not nurses:
        return {"site": fac["name"], "date": date, "shift_type": shift_type, "role": role,
                "texted": [], "note": f"no available {role} carers approved for this site"}

    result = _send_offers(nurses, fac, date, shift_type, shift_code)
    result["role"] = role
    return result


def tool_check_replies(date=None, **_):
    client = db.get_client()
    q = client.table("sms_adhoc_offers").select("*, nurses(first_name, last_name)")
    if date and _valid_date(date):
        q = q.eq("date", date)
    else:
        since = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        q = q.gte("created_at", since)
    rows = q.order("created_at", desc=True).limit(40).execute().data or []
    label = {"offered": "waiting", "accepted": "yes", "declined": "no", "failed": "text failed"}
    return {"offers": [{
        "carer": (r.get("nurses") or {}).get("first_name"),
        "site": r.get("facility_name"),
        "date": r["date"],
        "shift_type": r["shift_type"],
        "status": label.get(r["status"], r["status"]),
    } for r in rows]}



# --- create_shift ----------------------------------------------------------

BUBBLE_BASE = "https://knightingale.com.au/api/1.1/obj"

# Standard shift times per site: slug -> block -> [(code, start, end)].
SHIFT_TIMES = {
    "port_melbourne": {
        "Morning": [(None, "0700", "1500")],
        "Afternoon": [(None, "1430", "2215")],
        "Night": [(None, "2200", "0715")],
    },
    "mclean_lodge": {
        "Morning": [(None, "0730", "1530")],
        "Afternoon": [(None, "1515", "2230")],
        "Night": [(None, "2215", "0745")],
    },
    "williamstown": {
        "Morning": [("D6", "0600", "1400"), ("D7", "0700", "1500"), ("D9", "0900", "1700")],
        "Afternoon": [("A2", "1400", "2200"), ("A3", "1445", "2215")],
        "Night": [(None, "2200", "0700")],
    },
    "ron_con": {
        "Morning": [(None, "0700", "1500")],
        "Afternoon": [(None, "1400", "2200")],
        "Night": [(None, "2200", "0700")],
    },
    "angus_martin": {
        "Morning": [(None, "0700", "1500")],
        "Afternoon": [(None, "1500", "2200")],
        "Night": [(None, "2200", "0700")],
    },
    "eunice_seddon": {
        "Morning": [(None, "0700", "1500")],
        "Afternoon": [(None, "1430", "2215")],
        "Night": [(None, "2200", "0715")],
    },
    "gilgunya": {
        "Morning": [(None, "0700", "1500")],
        "Afternoon": [(None, "1430", "2100")],
        "Night": [(None, "2230", "0715")],
    },
    "brotherhood_st_laurence": {
        "Morning": [(None, "0700", "1500")],
        "Afternoon": [(None, "1445", "2215")],
        "Night": [(None, "2200", "0700")],
    },
}

EXTRA_LOCATION_IDS = {
    "gilgunya": "1782888571512x876198886010605600",
    "brotherhood_st_laurence": "1778383751696x989992016292812000",
}

ROLE_ALIASES = {
    "RN": "RN", "REGISTERED NURSE": "RN",
    "EN": "EN", "ENROLLED NURSE": "EN",
    "PCA": "PCA", "PERSONAL CARE ASSISTANT": "PCA", "PERSONAL CARE WORKER": "PCA",
    "PCW": "PCA", "AIN": "PCA",
    "DSW": "DSW", "DISABILITY SUPPORT WORKER": "DSW", "SUPPORT WORKER": "DSW",
}

MELB = ZoneInfo("Australia/Melbourne")


def _location_id(slug: str) -> str | None:
    if slug in EXTRA_LOCATION_IDS:
        return EXTRA_LOCATION_IDS[slug]
    for bubble_id, s in getattr(db, "LOCATION_ID_TO_SLUG", {}).items():
        if s == slug:
            return bubble_id
    return None


def _bubble_headers() -> dict:
    return {"Authorization": f"Bearer {os.environ['BUBBLE_API_TOKEN']}"}


# Victorian public holidays (from the `holidays` package data). Extend each year.
# Years not listed here are not checked and the reply says so.
VIC_PUBLIC_HOLIDAYS = {
    "2026-01-01", "2026-01-26", "2026-03-09", "2026-04-03", "2026-04-04",
    "2026-04-05", "2026-04-06", "2026-04-25", "2026-06-08", "2026-09-25",
    "2026-11-03", "2026-12-25", "2026-12-26", "2026-12-28",
    "2027-01-01", "2027-01-26", "2027-03-08", "2027-03-26", "2027-03-27",
    "2027-03-28", "2027-03-29", "2027-04-25", "2027-06-14", "2027-09-24",
    "2027-11-02", "2027-12-25", "2027-12-26", "2027-12-27", "2027-12-28",
}
HOLIDAY_YEARS = {2026, 2027}

# Residential Pricing record names in Bubble, by role then day kind.
PRICING_NAMES = {
    "EN": {"AM": "EN AM", "PM": "EN PM", "NS": "EN NS",
           "SAT": "EN SAT", "SUN": "EN SUN", "PH": "EN PH"},
    "PCA": {"AM": "PCA AM", "PM": "PCA PM", "NS": "PCA NS",
            "SAT": "PCA SAT", "SUN": "PCA SUN", "PH": "PCA P/H"},
    "RN": {"AM": "RN JNR AM", "PM": "RN JNR PM", "NS": "JNR RN NS",
           "SAT": "RN JNR SAT", "SUN": "RN JNR SUN", "PH": "RN JNR PH"},
}


def _day_kind(target, shift_type: str) -> tuple[str, bool]:
    """Pricing kind for a shift, by its START date: public holiday beats Sunday
    beats Saturday beats the weekday block. Returns (kind, holidays_checked)."""
    if target.year in HOLIDAY_YEARS:
        if target.isoformat() in VIC_PUBLIC_HOLIDAYS:
            return "PH", True
        checked = True
    else:
        checked = False
    wd = target.weekday()
    if wd == 6:
        return "SUN", checked
    if wd == 5:
        return "SAT", checked
    return {"Morning": "AM", "Afternoon": "PM", "Night": "NS"}[shift_type], checked


def _melb_date(iso: str):
    dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    return dt.astimezone(MELB).date()


def _get_pricing(name: str) -> dict | None:
    """Look up a Residential Pricing record in Bubble by its name. The Data API
    type is listed as "Residential Pricings", so that endpoint is tried first."""
    constraints = [{"key": "name", "constraint_type": "equals", "value": name}]
    last = None
    for endpoint in ("residentialpricings", "residentialpricing"):
        r = requests.get(
            f"{BUBBLE_BASE}/{endpoint}", headers=_bubble_headers(), timeout=20,
            params={"constraints": json.dumps(constraints), "limit": 5},
        )
        if r.status_code == 404:
            last = r
            continue
        r.raise_for_status()
        results = r.json().get("response", {}).get("results", [])
        return results[0] if results else None
    last.raise_for_status()
    return None


def _find_shift_template(location_id: str, start_num: int, role: str):
    """Most recent non-cancelled Bubble shift at this site with the same start time
    and role. Used ONLY for the things the pricing table does not hold: Bubble's
    own start/end numbers, the role value, address and supervisor."""
    constraints = [
        {"key": "location", "constraint_type": "equals", "value": location_id},
        {"key": "start time", "constraint_type": "equals", "value": start_num},
        {"key": "cancelled", "constraint_type": "equals", "value": "no"},
    ]
    r = requests.get(
        f"{BUBBLE_BASE}/shift", headers=_bubble_headers(), timeout=20,
        params={"constraints": json.dumps(constraints), "limit": 50,
                "sort_field": "Created Date", "descending": "true"},
    )
    r.raise_for_status()
    for t in r.json().get("response", {}).get("results", []):
        roles = {ROLE_ALIASES.get(str(x).strip().upper()) for x in (t.get("roles") or [])}
        if role in roles and t.get("end time") is not None:
            return t
    return None


RES_PRICING_KEY = "res pricing "


def _bubble_location(location_id: str) -> dict:
    """A site's Location record from Bubble (address, and supervisor if set there)."""
    # The Bubble data type is "Locations", so its Data API path is /locations.
    r = None
    for endpoint in ("locations", "location"):
        r = requests.get(f"{BUBBLE_BASE}/{endpoint}/{location_id}", headers=_bubble_headers(),
                         timeout=20)
        if r.status_code != 404:
            break
    r.raise_for_status()
    return r.json().get("response", {})


def _res_pricing_key(template: dict) -> str | None:
    """The Data API name of the Shift field linking to Residential Pricing, read
    off a real shift. Bubble keeps a field's original API name after a rename, so
    the editor label ("res pricing") can differ from what the API accepts."""
    keys = list(template.keys())
    logger.info("Template shift keys: %s", keys)
    for k in keys:
        kl = k.lower()
        if "pricing" in kl and "ndis" not in kl:
            return k
    # Bubble leaves empty fields out of the API response, so a template shift with no
    # pricing set doesn't show the key at all. Fall back to the known API name
    # (note the trailing space), confirmed working on a live create in Oct 2026.
    return RES_PRICING_KEY


def tool_create_shift(nurse_name, facility, date, shift_type, shift_code=None, _nurse=None, **_):
    if db.DEV:
        return {"error": "KLARRA_MODE is dev, so no shift was created."}
    if not _valid_date(date) or shift_type not in BLOCKS:
        return {"error": "bad date or shift_type"}
    target = datetime.strptime(date, "%Y-%m-%d").date()
    if target < _now_melb().date():
        return {"error": "that date is in the past, nothing created"}

    if _nurse:
        nurse, err = _nurse, None
    else:
        nurse, err = _resolve_nurse(nurse_name)
    if err:
        return err
    fac = db.find_facility_by_name(facility)
    if not fac:
        return {"error": f"could not match a site called '{facility}'"}
    slug = fac["slug"]
    options = (SHIFT_TIMES.get(slug) or {}).get(shift_type)
    if not options:
        return {"error": f"no standard {shift_type} times saved for {fac['name']}"}

    if len(options) > 1:
        wanted = (shift_code or "").strip().upper()
        pick = next((o for o in options if o[0] == wanted), None)
        if not pick:
            return {"needs_choice": [f"{c} {a}-{b}" for c, a, b in options],
                    "site": fac["name"], "shift_type": shift_type}
    else:
        pick = options[0]
    _code, start, end = pick

    role = str(nurse.get("role") or "").upper()
    if role not in ROLES:
        return {"error": f"{nurse['first_name']} has no staffed role on file"}
    location_id = _location_id(slug)
    carer_bid = db.nurse_bubble_id(nurse["id"])
    if not location_id:
        return {"error": f"no Bubble location id saved for {fac['name']}"}
    if not carer_bid:
        return {"error": f"{nurse['first_name']} has no Bubble id, cannot create the shift"}

    if role not in PRICING_NAMES:
        return {"error": (f"{role} shifts use NDIS pricing, not residential. "
                          "If this is an NDIS shift, ask Paul for the participant. "
                          "Nothing created.")}
    kind, holidays_checked = _day_kind(target, shift_type)
    pricing_name = PRICING_NAMES[role][kind]
    try:
        pricing = _get_pricing(pricing_name)
    except requests.HTTPError as e:
        return {"error": ("could not read the Residential Pricing table from Bubble "
                          f"({e.response.status_code}). Check it is ticked in Bubble "
                          "Settings, API, Data API. Nothing created.")}
    if not pricing:
        return {"error": f"no Residential Pricing record named '{pricing_name}'. Nothing created."}

    # Everything comes from Bubble's own tables (Location, Residential Pricing) and the
    # standard site times, never from copying an earlier shift.
    try:
        loc = _bubble_location(location_id)
    except Exception:
        logger.exception("Could not read Location %s from Bubble, using Supabase address", location_id)
        loc = {}
    addr = loc.get("address")
    addr_text = (addr.get("address") if isinstance(addr, dict) else addr) or fac.get("address")

    rate = float(pricing.get("rate") or 0)
    carer_pay = float(pricing.get("carer pay") or 0)
    hourly_rev = float(pricing.get("hourly revenue") or 0)

    s_dt = datetime(target.year, target.month, target.day,
                    int(start[:2]), int(start[2:]), tzinfo=MELB)
    e_dt = datetime(target.year, target.month, target.day,
                    int(end[:2]), int(end[2:]), tzinfo=MELB)
    if e_dt <= s_dt:
        e_dt = (datetime(target.year, target.month, target.day) + timedelta(days=1)).replace(
            hour=int(end[:2]), minute=int(end[2:]), tzinfo=MELB)
    midnight = datetime(target.year, target.month, target.day, tzinfo=MELB)

    # Two shifts on the same day are fine as long as the times don't overlap. Check the
    # day before and after too, since night shifts cross midnight.
    nearby = (db.get_client().table("shifts").select("start_time, end_time, date")
              .eq("nurse_id", nurse["id"])
              .gte("date", (target - timedelta(days=1)).isoformat())
              .lte("date", (target + timedelta(days=1)).isoformat())
              .neq("status", "cancelled").execute().data or [])
    for row in nearby:
        try:
            rs = datetime.fromisoformat(str(row["start_time"]).replace("Z", "+00:00"))
            re_ = datetime.fromisoformat(str(row["end_time"]).replace("Z", "+00:00"))
        except Exception:
            continue
        if rs < e_dt and s_dt < re_:
            other = f"{rs.astimezone(MELB):%a %d %b %H%M}-{re_.astimezone(MELB):%H%M}"
            return {"error": (f"{nurse['first_name']} already has a shift that overlaps "
                              f"({other}). Nothing created.")}

    # Facility shifts store the end time as the clock time (a night shift ending at
    # 0715 is 715, not 3115); Bubble works out it's the next day.
    start_num = int(start)
    end_num = int(end)

    # Facility shifts have a 30 minute unpaid break: an 8h shift is 7.5h.
    hours = round((e_dt - s_dt).total_seconds() / 3600 - 0.5, 2)

    payload = {
        "accepted": "yes", "cancelled": "no", "attended": "no",
        "invoiced": "no", "csv": "no",
        "carer": carer_bid,
        "location": location_id,
        "date": midnight.isoformat(),
        "start time": start_num,
        "end time": end_num,
        "hours": hours,
        "rate": rate,
        "fee": round(hours * rate, 2),
        "wage": round(hours * carer_pay, 2),
        "revenue": round(hours * hourly_rev, 2),
        "roles": [role],
        "address": addr_text,
        RES_PRICING_KEY: pricing["_id"],
        "supervisor": loc.get("supervisor") or "NO",
        "check in time": s_dt.isoformat(),
        "check out time": e_dt.isoformat(),
    }
    payload = {k: v for k, v in payload.items() if v is not None}

    r = requests.post(f"{BUBBLE_BASE}/shift", headers=_bubble_headers(),
                      json=payload, timeout=20)
    if not r.ok:
        logger.error("Bubble rejected shift create: %s %s %s", r.status_code, r.text, payload)
        return {"error": f"Bubble rejected the shift ({r.status_code}). Nothing created."}
    new_id = r.json().get("id")
    if not new_id:
        return {"error": "Bubble gave no shift id back. Check Bubble before retrying."}

    problems = []
    try:
        db.upsert_shift_from_push(
            bubble_shift_id=new_id, nurse_id=nurse["id"], date=date,
            shift_type=shift_type, start_time=s_dt.isoformat(), end_time=e_dt.isoformat(),
            status="confirmed", facility_id=fac["id"],
        )
        db.assign_availability(nurse["id"], date, shift_type)
        avail_bid = db.get_availability_bubble_id(nurse["id"], date, shift_type)
        if avail_bid:
            ar = requests.patch(f"{BUBBLE_BASE}/availability/{avail_bid}",
                                headers=_bubble_headers(), json={"available": False},
                                timeout=15)
            ar.raise_for_status()
    except Exception:
        logger.exception("Shift %s created in Bubble but follow-up sync failed", new_id)
        problems.append("shift is in Bubble but the Supabase or availability update failed")
    if not addr_text:
        problems.append("no address set, add it in Bubble")

    code_txt = f"{_code} " if _code else ""
    label = BLOCK_LABEL[shift_type]
    text = (f"Created: {nurse['first_name']}, {fac['name']}, {db.short_date(date)}, "
            f"{label} {code_txt}{start}-{end} ({hours:g}h). Pricing: {pricing_name}.")
    if not holidays_checked:
        text += " Public holidays are not checked for that year, so check the rate."
    if problems:
        text += " Warning: " + "; ".join(problems) + "."
    return {"reply_text": text, "bubble_shift_id": new_id}



# --- create_ndis_shift -----------------------------------------------------

# NDIS Pricing records by item number: (prefix, day kind) -> "item no".
NDIS_ITEM_NOS = {
    ("01", "daytime"): "01_011_0107_1_1",
    ("01", "evening"): "01_015_0107_1_1",
    ("01", "night"): "01_002_0107_1_1",
    ("01", "saturday"): "01_013_0107_1_1",
    ("01", "sunday"): "01_014_0107_1_1",
    ("01", "public_holiday"): "01_012_0107_1_1",
    ("04", "daytime"): "04_104_0125_6_1",
    ("04", "evening"): "04_103_0125_6_1",
    ("04", "saturday"): "04_105_0125_6_1",
    ("04", "sunday"): "04_106_0125_6_1",
    ("04", "public_holiday"): "04_102_0125_6_1",
    # 04 night does not exist in the NDIS Pricing table.
}


def _parse_hhmm(t: str) -> tuple[int, int] | None:
    digits = "".join(c for c in str(t) if c.isdigit())
    if len(digits) == 3:
        digits = "0" + digits
    if len(digits) != 4:
        return None
    h, m = int(digits[:2]), int(digits[2:])
    return (h, m) if h < 24 and m < 60 else None


def _get_ndis_pricing(item_no: str) -> dict | None:
    constraints = [{"key": "item no", "constraint_type": "equals", "value": item_no}]
    last = None
    for endpoint in ("ndispricing", "ndispricings"):
        r = requests.get(
            f"{BUBBLE_BASE}/{endpoint}", headers=_bubble_headers(), timeout=20,
            params={"constraints": json.dumps(constraints), "limit": 5},
        )
        if r.status_code == 404:
            last = r
            continue
        r.raise_for_status()
        results = r.json().get("response", {}).get("results", [])
        return results[0] if results else None
    last.raise_for_status()
    return None


def _bubble_user(bubble_id: str) -> dict:
    r = requests.get(f"{BUBBLE_BASE}/user/{bubble_id}", headers=_bubble_headers(), timeout=20)
    r.raise_for_status()
    return r.json().get("response", {})


def _resolve_participant(name: str) -> tuple[dict | None, dict | None]:
    """Match a typed participant name against the participants table (first names).
    Returns (participant_row, None) or (None, error_dict)."""
    import difflib
    parts = name.strip().split()
    if not parts:
        return None, {"name": name, "problem": "not_found"}
    first, last = parts[0].lower(), (" ".join(parts[1:]).lower() or None)
    rows = db.get_client().table("participants").select("id, name, bubble_id").execute().data or []
    matches = [r for r in rows if (r.get("name") or "").strip().lower() == first]
    if not matches:
        names = {(r.get("name") or "").strip().lower(): r for r in rows}
        close = difflib.get_close_matches(first, names.keys(), n=3, cutoff=0.75)
        matches = [names[c] for c in close]
    if not matches:
        return None, {"name": name, "problem": "not_found"}
    if len(matches) == 1:
        return matches[0], None

    labelled = []
    for m in matches:
        try:
            u = _bubble_user(m["bubble_id"])
        except Exception:
            u = {}
        full = f"{m['name']} {u.get('last name') or ''}".strip()
        labelled.append((m, full))
    if last:
        narrowed = [m for m, full in labelled if full.lower().endswith(last)]
        if len(narrowed) == 1:
            return narrowed[0], None
    return None, {"name": name, "problem": "ambiguous", "matches": [f for _, f in labelled]}


def tool_create_ndis_shift(nurse_name, participant, date, start_time, end_time,
                           item_prefix, day_kind, **_):
    if db.DEV:
        return {"error": "KLARRA_MODE is dev, so no shift was created."}
    if not _valid_date(date):
        return {"error": "bad date"}
    target = datetime.strptime(date, "%Y-%m-%d").date()
    if target < _now_melb().date():
        return {"error": "that date is in the past, nothing created"}
    item_no = NDIS_ITEM_NOS.get((str(item_prefix), day_kind))
    if not item_no:
        return {"error": f"there is no NDIS item for {item_prefix} {day_kind}. Nothing created."}

    st, en = _parse_hhmm(start_time), _parse_hhmm(end_time)
    if not st or not en:
        return {"error": "could not read the start or end time"}
    if st[0] < 6:
        return {"error": "shifts starting between 00:00 and 05:59 are not supported yet. "
                         "Create that one in Bubble."}

    nurse, err = _resolve_nurse(nurse_name)
    if err:
        return err
    part, err = _resolve_participant(participant)
    if err:
        return err
    carer_bid = db.nurse_bubble_id(nurse["id"])
    if not carer_bid:
        return {"error": f"{nurse['first_name']} has no Bubble id, cannot create the shift"}

    s_dt = datetime(target.year, target.month, target.day, st[0], st[1], tzinfo=MELB)
    e_dt = datetime(target.year, target.month, target.day, en[0], en[1], tzinfo=MELB)
    overnight = e_dt <= s_dt
    if overnight:
        e_dt = (datetime(target.year, target.month, target.day) + timedelta(days=1)).replace(
            hour=en[0], minute=en[1], tzinfo=MELB)
    hours = round((e_dt - s_dt).total_seconds() / 3600, 2)
    if hours <= 0 or hours > 24:
        return {"error": "those times do not make a valid shift"}
    # Bubble stores time past midnight on an overnight shift as 24xx.
    start_num = st[0] * 100 + st[1]
    end_num = en[0] * 100 + en[1] + (2400 if overnight else 0)

    client = db.get_client()
    same_day = (client.table("shifts").select("start_time, end_time, participant_id")
                .eq("nurse_id", nurse["id"]).eq("date", date)
                .neq("status", "cancelled").execute().data or [])
    for row in same_day:
        try:
            rs = datetime.fromisoformat(str(row["start_time"]).replace("Z", "+00:00"))
            re_ = datetime.fromisoformat(str(row["end_time"]).replace("Z", "+00:00"))
        except Exception:
            return {"error": f"{nurse['first_name']} already has a shift on {date}. Nothing created."}
        if rs < e_dt and s_dt < re_:
            return {"error": f"{nurse['first_name']} already has a shift that overlaps. Nothing created."}
    dup = (client.table("shifts").select("id").eq("participant_id", part["id"])
           .eq("date", date).eq("start_time", s_dt.isoformat())
           .neq("status", "cancelled").limit(1).execute().data)
    if dup:
        return {"error": f"{part['name']} already has a shift at that time. Nothing created."}

    try:
        pricing = _get_ndis_pricing(item_no)
    except requests.HTTPError as e:
        return {"error": ("could not read the NDIS Pricing table from Bubble "
                          f"({e.response.status_code}). Nothing created.")}
    if not pricing:
        return {"error": f"no NDIS Pricing record with item no {item_no}. Nothing created."}

    try:
        pu = _bubble_user(part["bubble_id"])
    except Exception:
        return {"error": f"could not read {part['name']} from Bubble. Nothing created."}
    addr = pu.get("address")
    addr_text = addr.get("address") if isinstance(addr, dict) else addr

    price = float(pricing.get("item price") or 0)
    carer_pay = float(pricing.get("carer pay") or 0)
    hourly_rev = float(pricing.get("hourly revenue") or 0)
    midnight = datetime(target.year, target.month, target.day, tzinfo=MELB)

    payload = {
        "accepted": "yes", "cancelled": "no", "attended": "no", "invoiced": "no",
        "carer": carer_bid,
        "participant": part["bubble_id"],
        "coordinator": pu.get("coordinator"),
        "address": addr_text,
        "date": midnight.isoformat(),
        "start time": start_num,
        "end time": end_num,
        "hours": hours,
        "rate": price,
        "fee": round(hours * price, 2),
        "wage": round(hours * carer_pay, 2),
        "revenue": round(hours * hourly_rev, 2),
        "ndis pricing": pricing["_id"],
        "roles": ["DSW"],
        "recurring": "no",
    }
    payload = {k: v for k, v in payload.items() if v is not None}

    r = requests.post(f"{BUBBLE_BASE}/shift", headers=_bubble_headers(),
                      json=payload, timeout=20)
    if not r.ok:
        logger.error("Bubble rejected NDIS shift create: %s %s %s", r.status_code, r.text, payload)
        return {"error": f"Bubble rejected the shift ({r.status_code}). Nothing created."}
    new_id = r.json().get("id")
    if not new_id:
        return {"error": "Bubble gave no shift id back. Check Bubble before retrying."}

    shift_type = "Morning" if st[0] < 12 else "Afternoon" if st[0] < 18 else "Night"
    problems = []
    try:
        db.upsert_shift_from_push(
            bubble_shift_id=new_id, nurse_id=nurse["id"], date=date,
            shift_type=shift_type, start_time=s_dt.isoformat(), end_time=e_dt.isoformat(),
            status="confirmed", participant_id=part["id"],
        )
        db.assign_availability(nurse["id"], date, shift_type)
        avail_bid = db.get_availability_bubble_id(nurse["id"], date, shift_type)
        if avail_bid:
            ar = requests.patch(f"{BUBBLE_BASE}/availability/{avail_bid}",
                                headers=_bubble_headers(), json={"available": False},
                                timeout=15)
            ar.raise_for_status()
    except Exception:
        logger.exception("NDIS shift %s created in Bubble but follow-up sync failed", new_id)
        problems.append("shift is in Bubble but the Supabase or availability update failed")

    text = (f"Created NDIS shift: {nurse['first_name']} with {part['name']}, "
            f"{db.short_date(date)}, {st[0]:02d}{st[1]:02d}-{en[0]:02d}{en[1]:02d} "
            f"({hours:g}h). Pricing: {item_prefix} {day_kind.replace('_', ' ')}.")
    if problems:
        text += " Warning: " + "; ".join(problems) + "."
    return {"reply_text": text, "bubble_shift_id": new_id}


def tool_set_reminder(remind_at, message, _phone=None, _body=None, **_):
    return reminders.add(_phone, message, remind_at, source_text=_body)


def tool_list_reminders(_phone=None, **_):
    return reminders.list_pending(_phone)


def tool_cancel_reminder(reminder_id, _phone=None, **_):
    return reminders.cancel(_phone, reminder_id)


def tool_message_carer(nurse_names, message, **_):
    if db.MID:
        return {"error": "KLARRA_MODE is mid, so carers cannot be contacted. Nothing sent."}
    names = [n for n in (nurse_names or []) if str(n).strip()]
    if not names:
        return {"error": "No carer named."}
    resolved, problems = [], []
    for name in names:
        nurse, candidates = db.find_nurse_by_name(name)
        if nurse:
            resolved.append(nurse)
        elif candidates:
            opts = "; ".join(db.nurse_label(c) for c in candidates)
            problems.append(f"'{name}' could be {opts}. Ask Paul which one, then use the name "
                            "plus the last 3 digits of their phone number")
        else:
            problems.append(f"no carer called '{name}'")
    if problems:
        return {"error": "Nothing sent: " + "; ".join(problems)}
    results = [helpdesk.relay_to_carer(n, message) for n in resolved]
    return {"results": results}


def tool_query_database(sql, **_):
    return klarra_data.query(sql)


def tool_set_topic_mode(topic, mode, **_):
    return helpdesk.set_topic_mode(topic, mode, by="paul")


# --- Knightingale app roster (shifts and events live there since the 22 Nov switch-over) ---

APP_URL = (os.environ.get("CARERTEXTS_URL") or "https://knightingale.com.au").rstrip("/")
APP_SECRET = (os.environ.get("CARERTEXTS_SECRET") or "").strip()


def _app_roster(action: str, **fields) -> dict:
    """POST to the app's /api/klarra/roster. Returns its JSON, or {"error": ...}."""
    if not APP_SECRET:
        return {"error": "CARERTEXTS_SECRET is not set on this service"}
    body = {"action": action, **{k: v for k, v in fields.items() if v not in (None, "")}}
    r = requests.post(f"{APP_URL}/api/klarra/roster", json=body,
                      headers={"Authorization": f"Bearer {APP_SECRET}"}, timeout=30)
    try:
        data = r.json()
    except ValueError:
        return {"error": f"app returned HTTP {r.status_code}"}
    if not data.get("ok"):
        return {"error": data.get("error") or f"app returned HTTP {r.status_code}"}
    data.pop("ok", None)
    return data


def tool_find_shifts(from_date, carer=None, participant=None, to_date=None, **_):
    return _app_roster("find_shifts", carer=carer, participant=participant, **{"from": from_date, "to": to_date})


def tool_edit_shift(shift_id, date=None, start_time=None, end_time=None, **_):
    return _app_roster("edit_shift", id=shift_id, day=date, start=start_time, end=end_time)


def tool_create_event(participant, date, time, details, where=None, **_):
    return _app_roster("create_event", participant=participant, day=date, time=time, details=details, where=where)


TOOL_FUNCS = {
    "find_shifts": tool_find_shifts,
    "edit_shift": tool_edit_shift,
    "create_event": tool_create_event,
    "set_topic_mode": tool_set_topic_mode,
    "query_database": tool_query_database,
    "message_carer": tool_message_carer,
    "check_availability": tool_check_availability,
    "check_nurse": tool_check_nurse,
    "offer_shift": tool_offer_shift,
    "fill_shift": tool_fill_shift,
    "check_replies": tool_check_replies,
    "create_shift": tool_create_shift,
    "create_ndis_shift": tool_create_ndis_shift,
    "set_reminder": tool_set_reminder,
    "list_reminders": tool_list_reminders,
    "cancel_reminder": tool_cancel_reminder,
}

# Tools that need to know who is texting (reminders are per phone).
PHONE_TOOLS = {"set_reminder", "list_reminders", "cancel_reminder"}


def _call(name: str, args: dict, phone: str | None = None, body: str | None = None):
    fn = TOOL_FUNCS.get(name)
    if not fn:
        return {"error": f"unknown tool {name}"}
    args = dict(args or {})
    if name in PHONE_TOOLS:
        args["_phone"] = phone
        args["_body"] = body
    try:
        return fn(**args)
    except Exception as e:
        logger.exception("Tool %s failed", name)
        return {"error": f"{name} failed: {e}"}


# --- conversation memory ---------------------------------------------------

def _load_history(phone: str) -> list:
    try:
        r = (db.get_client().table("admin_threads").select("messages, updated_at")
             .eq("phone", phone).limit(1).execute())
    except Exception:
        logger.exception("Could not load admin thread")
        return []
    if not r.data:
        return []
    row = r.data[0]
    try:
        updated = datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))
        if datetime.now(timezone.utc) - updated > timedelta(minutes=THREAD_MINUTES):
            return []
    except Exception:
        return []
    msgs = row.get("messages") or []
    return [m for m in msgs if m.get("role") in ("user", "assistant") and m.get("content")]


def _save_history(phone: str, messages: list) -> None:
    messages = messages[-MAX_HISTORY:]
    while messages and messages[0]["role"] != "user":
        messages = messages[1:]
    try:
        db.get_client().table("admin_threads").upsert({
            "phone": phone,
            "messages": messages,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
    except Exception:
        logger.exception("Could not save admin thread")


PROMISE_PHRASES = ("i'll ", "i will ", "let me ", "i'm going to ", "i am going to ",
                   "kick them off", "on it", "doing it now", "creating them now",
                   "will do that now", "one moment", "give me a sec")


def _sounds_like_a_promise(text: str) -> bool:
    t = text.lower().replace("\u2019", "'")
    return any(p in t for p in PROMISE_PHRASES)


# --- entry point -----------------------------------------------------------

def run(phone: str, body: str) -> str | None:
    """Handle one text from Paul. Returns the reply text, or None if the message
    isn't for the admin agent (caller should continue normal routing)."""
    history = _load_history(phone)
    user_msg = {"role": "user", "content": body}
    messages = history + [user_msg]
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    used_tools = False
    nudged = False
    for _ in range(MAX_STEPS):
        resp = client.messages.create(
            model=MODEL, max_tokens=1500, system=_system(),
            tools=TOOLS, messages=messages,
        )
        if resp.stop_reason != "tool_use":
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            if not text:
                return None
            # Promised to do something but called no tools: make it actually do it.
            if not used_tools and not nudged and _sounds_like_a_promise(text):
                nudged = True
                messages.append({"role": "assistant", "content": text})
                messages.append({"role": "user", "content": (
                    "[system] You haven't done it yet. Call the tools now to do what Paul "
                    "asked, then reply with what actually happened.")})
                continue
            _save_history(phone, history + [user_msg, {"role": "assistant", "content": text}])
            return text

        messages.append({"role": "assistant", "content": resp.content})
        used_tools = True
        results = []
        for block in resp.content:
            if block.type != "tool_use":
                continue
            if block.name == "not_an_admin_request":
                return None
            logger.info("Admin agent tool %s %s", block.name, block.input)
            result = _call(block.name, block.input, phone=phone, body=body)
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": json.dumps(result, default=str)[:klarra_data.MAX_RESULT_CHARS],
            })
        messages.append({"role": "user", "content": results})

    return "Sorry, that took too many steps. Can you try again?"


# --- carer said YES to an offer: create the shift --------------------------

def create_shift_for_offer(offer: dict) -> str:
    """A carer accepted an ad hoc offer: create the shift in Bubble (and Supabase) and
    return the text for Paul. In a group offer only the first YES gets the shift."""
    client = db.get_client()
    nurse = db.get_nurse(offer["nurse_id"]) or {}
    name = nurse.get("first_name") or "Carer"
    what = (f"the {offer['shift_type']} shift at {offer.get('facility_name') or 'the site'} "
            f"on {db.pretty_date(offer['date'])}")

    if offer.get("batch_id"):
        taken = (client.table("sms_adhoc_offers").select("id, nurses(first_name)")
                 .eq("batch_id", offer["batch_id"]).neq("id", offer["id"])
                 .not_.is_("shift_created", "null").limit(1).execute().data or [])
        if taken:
            other = (taken[0].get("nurses") or {}).get("first_name") or "someone else"
            return f"{name} also said yes to {what}, but I'd already created it for {other}."

    # Claim it so a second YES in the same batch can't create a duplicate.
    client.table("sms_adhoc_offers").update({"shift_created": "pending"}).eq("id", offer["id"]).execute()
    result = tool_create_shift(
        nurse_name=name, facility=offer.get("facility_name") or "", date=offer["date"],
        shift_type=offer["shift_type"], shift_code=offer.get("shift_code"), _nurse=nurse,
    )
    if result.get("bubble_shift_id"):
        client.table("sms_adhoc_offers").update(
            {"shift_created": result["bubble_shift_id"]}).eq("id", offer["id"]).execute()
        return f"{name} confirmed {what}. I've created the shift in Bubble."

    client.table("sms_adhoc_offers").update({"shift_created": None}).eq("id", offer["id"]).execute()
    if result.get("needs_choice"):
        return (f"{name} confirmed {what}, but I need the shift code to create it: "
                f"{', '.join(result['needs_choice'])}. Text me e.g. 'create it D7'.")
    problem = result.get("error") or result.get("problem") or "unknown problem"
    return f"{name} confirmed {what}, but I couldn't create the shift: {problem}"


# --- group reply summary ---------------------------------------------------

def batch_summary(batch_id: str | None) -> str | None:
    """One-line summary once every carer in a group offer has replied. Returns None
    for single offers, missing batches, or while anyone is still outstanding."""
    if not batch_id:
        return None
    rows = (db.get_client().table("sms_adhoc_offers")
            .select("*, nurses(first_name)")
            .eq("batch_id", batch_id).order("created_at").execute().data or [])
    if len(rows) < 2 or any(r["status"] == "offered" for r in rows):
        return None
    parts = []
    for r in rows:
        name = (r.get("nurses") or {}).get("first_name") or "Carer"
        word = {"accepted": "YES", "declined": "NO"}.get(r["status"], "text failed")
        parts.append(f"{name} {word}")
    first = rows[0]
    return (f"All replied for {first.get('facility_name') or 'the site'} "
            f"{first['shift_type']} {db.short_date(first['date'])}: {', '.join(parts)}.")
