"""
Recurring shift generator — runs weekly. For every active recurring_shift_template,
creates that week's Shift in Bubble (with the same fields Paul's manual "Create a new
Shift" workflow sets), then pushes it into Supabase, keyed on the new shift's Bubble
_id, and flips the nurse's availability the same way shift_sync_webhook.py does.

Cadence: each template's NEXT shift date is always the last shift generated for that
template, plus 7 days — not "the matching weekday in whatever week the cron happens to
run" — so the schedule is anchored to actual shift history and stays correct even if
a run is skipped or run late. A template always has at least one shift (the one that
originally triggered it), so the "no shift yet" fallback below should be rare.

Idempotent: if a template already has a shift for its target date (e.g. the cron ran
twice, or was re-triggered manually), it's skipped rather than duplicated.

Run:  python agent/recurring_shift_generator.py
"""

import os
import logging
from datetime import date as _date, datetime, timedelta
from zoneinfo import ZoneInfo

import certifi
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

from dotenv import load_dotenv
import requests

import db

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("recurring-shift-generator")

BUBBLE_BASE = "https://knightingale.com.au/api/1.1/obj"
BUBBLE_TOKEN = os.environ["BUBBLE_API_TOKEN"]
BUBBLE_HEADERS = {"Authorization": f"Bearer {BUBBLE_TOKEN}"}


def hhmm(t) -> str:
    """Supabase returns a `time` column as 'HH:MM:SS' (or already 'HH:MM') —
    normalise to 'HH:MM'."""
    return str(t)[:5]


def hhmm_to_bubble_num(t) -> int:
    """'09:00' -> 900, '14:30' -> 1430 — matches sync_bubble.py's reading convention,
    so a shift this script creates reads back the same way the nightly sync expects."""
    h, m = hhmm(t).split(":")
    return int(h) * 100 + int(m)


def template_start_num(template: dict) -> int:
    """The shift's start in Bubble's own number format. A template flagged
    start_crosses_midnight originally used Bubble's 2400+ form (midnight is 2400,
    not 0), and that exact form is restored here."""
    n = hhmm_to_bubble_num(template["start_time"])
    return n + 2400 if template.get("start_crosses_midnight") else n


def template_end_num(template: dict) -> int:
    n = hhmm_to_bubble_num(template["end_time"])
    return n + 2400 if template.get("end_crosses_midnight") else n


def shift_type_from_start(start_num: int) -> str:
    """Morning/Afternoon/Night from Bubble's numeric start (same rule as the
    webhook, so a 2400 midnight start is Night, not Morning)."""
    h = int(start_num) // 100
    if h < 12:
        return "Morning"
    if h < 18:
        return "Afternoon"
    return "Night"


def melbourne_utc_offset_hours(date_str: str) -> int:
    """The correct UTC offset for Melbourne on THIS specific calendar date (10 for
    AEST, 11 for AEDT), using real daylight-saving rules — not a hardcoded seasonal
    constant. This matters because a shift generated today can be dated for a day
    that's already on the other side of the DST transition (e.g. generating next
    Monday's shift while today is still AEST, but Monday is already AEDT)."""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(
        hour=0, minute=0, tzinfo=ZoneInfo("Australia/Melbourne")
    )
    return int(dt.utcoffset().total_seconds() // 3600)


def build_timestamps(date_str: str, start_hhmm: str, end_hhmm: str) -> tuple[str, str]:
    """Same convention as shift_sync_webhook.py / sync_bubble.py, but using the
    correct Melbourne offset for each date involved rather than a hardcoded
    seasonal constant. End rolls to the next day if it's an overnight shift, and
    that end_date gets its own offset computed separately (it can land on the
    other side of a DST transition from the start date)."""
    start_offset = melbourne_utc_offset_hours(date_str)
    start_ts = f"{date_str} {start_hhmm}:00+{start_offset}"
    if end_hhmm <= start_hhmm:
        y, m, d = map(int, date_str.split("-"))
        end_date = (_date(y, m, d) + timedelta(days=1)).isoformat()
    else:
        end_date = date_str
    end_offset = melbourne_utc_offset_hours(end_date)
    end_ts = f"{end_date} {end_hhmm}:00+{end_offset}"
    return start_ts, end_ts


def push_availability_to_bubble(availability_bubble_id: str, available: bool) -> None:
    try:
        r = requests.patch(
            f"{BUBBLE_BASE}/availability/{availability_bubble_id}",
            headers=BUBBLE_HEADERS,
            json={"available": available},
            timeout=15,
        )
        r.raise_for_status()
    except Exception:
        logger.exception("Failed to push availability back to Bubble (%s)",
                         availability_bubble_id)


def _add_month(d: _date, anchor_day: int) -> _date:
    """Same day of the month, one month on (the 31st becomes the month's last day)."""
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    nxt = _date(y + (m == 12), 1 if m == 12 else m + 1, 1) - timedelta(days=1)
    return _date(y, m, min(anchor_day, nxt.day))


def _step(d: _date, frequency: str, anchor_day: int) -> _date:
    if frequency == "monthly":
        return _add_month(d, anchor_day)
    return d + timedelta(days=14 if frequency == "fortnightly" else 7)


def next_target_date(template: dict) -> str:
    """This template's next shift date: the series' last shift plus one step (a week, a
    fortnight, or the same date next month), moved forward a step at a time if that is
    not after today, so a shift is never created in the past. Missed or late runs don't
    create a backlog either: you only ever get the next future occurrence. If the
    template somehow has no shifts yet, it is the next occurrence of its weekday."""
    today = datetime.now(ZoneInfo("Australia/Melbourne")).date()
    frequency = template.get("frequency") or "weekly"
    last = db.latest_shift_date_for_template(template["id"])
    if last:
        y, m, d = map(int, str(last)[:10].split("-"))
        target = _step(_date(y, m, d), frequency, d)
        while target <= today:
            target = _step(target, frequency, d)
        return target.isoformat()
    days_ahead = (template["day_of_week"] - today.weekday()) % 7 or 7
    return (today + timedelta(days=days_ahead)).isoformat()


def create_bubble_shift(template: dict, target_date: str, away: bool = False) -> str | None:
    """Create the Shift object in Bubble with the same fields as Paul's manual
    'Create a new Shift' workflow, using this template's stored, fixed values.
    If the carer is away that day, the shift is made with no carer (and not marked
    recurring, so filling it doesn't move the series to the cover carer).
    Returns the new shift's Bubble _id, or None on failure."""
    carer_bubble_id = db.nurse_bubble_id(template["nurse_id"])
    participant_bid = db.participant_bubble_id(template["participant_id"])
    if not (carer_bubble_id and participant_bid):
        logger.error("Template %s: missing carer or participant Bubble id, skipping",
                     template["id"])
        return None

    hours = template.get("hours") or 0
    rate = template.get("rate") or 0
    wage_rate = template.get("wage") or 0
    revenue_rate = template.get("revenue_rate") or 0

    payload = {
        "accepted": "yes",
        "cancelled": "no",
        "attended": "no",
        "invoiced": "no",
        "carer": carer_bubble_id,
        "participant": participant_bid,
        "coordinator": template.get("coordinator_bubble_id"),
        "address": template.get("participant_address"),
        # Melbourne midnight, expressed with the correct offset for THIS target
        # date (see melbourne_utc_offset_hours) — sending UTC midnight here
        # instead would display as 10am/11am in Bubble, since Bubble shows
        # dates in local time.
        "date": f"{target_date}T00:00:00+{melbourne_utc_offset_hours(target_date):02d}:00",
        "start time": template_start_num(template),
        "end time": template_end_num(template),
        "hours": hours,
        "ndis pricing": template.get("ndis_code_bubble_id"),
        "rate": rate,
        "fee": hours * rate,
        "wage": hours * wage_rate,
        "revenue": hours * revenue_rate,
        "roles": ["DSW"],
        # Assumption: Bubble's recurring field is a yes/no text value, same
        # convention as accepted/cancelled/attended/invoiced above.
        "recurring": "yes",
    }
    if away:
        for k in ("carer", "recurring"):
            payload.pop(k)
        payload["accepted"] = "no"
    try:
        r = requests.post(f"{BUBBLE_BASE}/shift", headers=BUBBLE_HEADERS,
                          json=payload, timeout=20)
        if not r.ok:
            logger.error("Bubble rejected shift create for template %s: %s %s\nPayload: %s",
                        template["id"], r.status_code, r.text, payload)
            return None
        return r.json().get("id")
    except Exception:
        logger.exception("Failed to create Bubble shift for template %s", template["id"])
        return None


def roster_line(template: dict, target_date: str) -> str:
    """One bullet for the carer's text: 'Sat 17 Oct, 0900 - 1700 : Jane Smith'."""
    y, m, d = map(int, target_date.split("-"))
    day = _date(y, m, d)
    start = hhmm(template["start_time"]).replace(":", "")
    end = hhmm(template["end_time"]).replace(":", "")
    participant = db.get_participant(template["participant_id"]) or {}
    name = (participant.get("name") or "").strip()
    line = f"{day.strftime('%a')} {day.day} {day.strftime('%b')}, {start} - {end}"
    return f"{line} : {name}" if name else line


def generate_for_template(template: dict) -> tuple | None:
    """Returns (nurse_id, target_date, start_time, line) if a shift was actually
    generated this run, else None (already existed for this date, or creation
    failed). main() uses this to know which nurses to text and which shifts to list."""
    target_date = next_target_date(template)

    # Only ever one week ahead (Friday run: Monday to the Sunday after next, 3 to 9 days out), so an
    # extra run, such as the one Railway starts on every deploy, never adds a second week of shifts.
    today = datetime.now(ZoneInfo("Australia/Melbourne")).date()
    if target_date > (today + timedelta(days=9)).isoformat():
        logger.info("Template %s: next shift %s is already more than a week out, skipping",
                    template["id"], target_date)
        return None

    if db.shift_exists_for_template(template["id"], target_date):
        logger.info("Template %s: shift for %s already exists, skipping",
                    template["id"], target_date)
        return None

    # Carer away that day (holiday or sick, from the Knightingale app): make the shift with no carer.
    away = db.carer_is_away(db.nurse_bubble_id(template["nurse_id"]) or "", target_date)
    new_bubble_id = create_bubble_shift(template, target_date, away)
    if not new_bubble_id:
        return None

    start_ts, end_ts = build_timestamps(
        target_date, hhmm(template["start_time"]), hhmm(template["end_time"])
    )
    shift_type = shift_type_from_start(template_start_num(template))

    db.upsert_shift_from_push(
        bubble_shift_id=new_bubble_id,
        nurse_id=template["nurse_id"],
        date=target_date,
        shift_type=shift_type,
        start_time=start_ts,
        end_time=end_ts,
        status="open" if away else "confirmed",
        participant_id=template["participant_id"],
        recurring_template_id=template["id"],
    )

    if away:
        logger.info("Generated shift %s for template %s (%s %s) with no carer: carer is away",
                    new_bubble_id, template["id"], target_date, shift_type)
        return None

    db.assign_availability(template["nurse_id"], target_date, shift_type)
    avail_bubble_id = db.get_availability_bubble_id(
        template["nurse_id"], target_date, shift_type
    )
    if avail_bubble_id:
        push_availability_to_bubble(avail_bubble_id, available=False)

    logger.info("Generated shift %s for template %s (%s %s)",
                new_bubble_id, template["id"], target_date, shift_type)
    return (template["nurse_id"], target_date, hhmm(template["start_time"]),
            roster_line(template, target_date))


def main():
    templates = db.get_active_recurring_templates()
    logger.info("Found %d active recurring templates", len(templates))
    made = 0
    for t in templates:
        try:
            if generate_for_template(t):
                made += 1
        except Exception:
            logger.exception("Failed generating shift for template %s", t.get("id"))
    # The "next week's roster is up" text now goes from the Knightingale app on Sunday at 6pm.
    logger.info("Generated %d shift(s)", made)


if __name__ == "__main__":
    main()
