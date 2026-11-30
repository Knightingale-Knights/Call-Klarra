"""
Shift sync webhook — receives a one-off shift created/edited in Bubble and pushes it
into Supabase, keyed on the shift's own Bubble _id so an edit updates instead of
duplicating.

If the shift is flagged recurring, also finds or creates a matching
recurring_shift_templates row (participant + nurse + weekday + start time). On
creation, the template also captures the fixed billing/address details (coordinator,
participant address, NDIS code, hours, rate, wage, revenue) from THIS shift, since
Paul confirmed these stay the same for a given recurring shift going forward.

EDITS: if the shift already belongs to a weekly series, an edit with Recurring = yes
updates that series' template in place (no second series is created), as long as the
shift is dated today or later. Recurring = no leaves the series alone.

Either way, flips the nurse's Supabase availability row to 'assigned' for that
date/shift_type, then pushes that change back to Bubble's own Availability record
(available=false) so the Bubble UI stays in sync.

Bubble workflow contract (on shift created/edited), POST form fields:
  shift_bubble_id       - the Shift thing's own _id
  nurse_bubble_id       - the assigned carer's _id
  date                  - YYYY-MM-DD
  start_time            - Bubble's own numeric time format, e.g. 900, 1430
  end_time              - same numeric format
  status                - confirmed|completed|cancelled (Bubble's shift status)
  recurring             - "yes"/"no" (Bubble's own dropdown value) or "true"/"false"
  frequency             - optional: weekly, fortnightly or monthly (omit to leave a series as it is; new = weekly)
  facility_slug         - one of the known facility slugs, OR
  participant_bubble_id - the Participant thing's _id (send exactly one of these two)

  Only needed when recurring is true (captured once, on the template):
  coordinator_bubble_id - the participant's coordinator's _id
  participant_address   - the participant's address, as text
  ndis_code_bubble_id   - the NDIS Pricing item's _id
  ndis_code_text        - the NDIS item's display code/name
  hours                 - hours for this shift (number)
  rate                  - the NDIS item's price (number)
  wage                  - the carer's pay rate (number)
  revenue               - the item's hourly revenue rate (number)

DELETES: Bubble calls /shift-delete (POST form field shift_bubble_id) when a shift is
deleted. The shift is removed from Supabase and its weekly series is stopped.

shift_type (Morning/Afternoon/Night) is derived from start_time here, so Bubble
doesn't need to compute or send it.

Run:  python agent/shift_sync_webhook.py
"""

import os
import logging
from datetime import date as _date, datetime, timedelta
from zoneinfo import ZoneInfo

import certifi
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

from dotenv import load_dotenv
from flask import Flask, request, jsonify
import requests

import db

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("shift-sync")

app = Flask(__name__)

BUBBLE_BASE = "https://knightingale.com.au/api/1.1/obj"
BUBBLE_TOKEN = os.environ["BUBBLE_API_TOKEN"]
BUBBLE_HEADERS = {"Authorization": f"Bearer {BUBBLE_TOKEN}"}


def num_to_hhmm(n) -> str:
    """Bubble's numeric time (900, 1430) -> 'HH:MM'. Bubble represents a time past
    midnight on an overnight shift as >=2400 (e.g. 2430 for 12:30am) rather than
    wrapping — Postgres's `time` type only accepts 00:00-23:59, so the hour is
    wrapped mod 24 here. build_timestamps' end<=start comparison still correctly
    detects this as crossing into the next day once wrapped."""
    n = int(n)
    h, m = n // 100, n % 100
    h = h % 24
    return f"{h:02d}:{m:02d}"


def shift_type_from_start(n) -> str:
    """Classify a shift by its start hour — same convention as sync_bubble.py."""
    h = int(n) // 100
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
    """Turn a date + two HH:MM times into full timestamptz strings, using the
    correct Melbourne offset for each date involved. An overnight shift (end <=
    start) rolls the end timestamp to the next calendar day, which can itself sit
    on the other side of a DST transition — so the end offset is computed from
    end_date, not assumed to match the start offset."""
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
    """PATCH the Availability record's own 'available' field back in Bubble."""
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


def _num(v):
    """Best-effort float parse for optional numeric form fields; None if blank/absent."""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except ValueError:
        return None


def ensure_participant(bubble_id: str) -> int | None:
    """Supabase id for this participant. If they are not in Supabase yet (a participant
    added in Bubble since the last participant sync), fetch them from Bubble and add
    them now, named by first name like sync_participants.py does. None if Bubble
    cannot supply them either."""
    pid = db.participant_id_by_bubble(bubble_id)
    if pid:
        return pid
    try:
        r = requests.get(f"{BUBBLE_BASE}/user/{bubble_id}", headers=BUBBLE_HEADERS, timeout=15)
        r.raise_for_status()
        user = r.json().get("response") or {}
    except Exception:
        logger.exception("Could not fetch participant %s from Bubble", bubble_id)
        return None
    name = user.get("first name")
    if not name:
        logger.warning("Participant %s has no first name in Bubble, not added", bubble_id)
        return None
    resp = db.get_client().table("participants").insert(
        {"name": name, "bubble_id": bubble_id}
    ).execute()
    logger.info("Added new participant %s (%s) to Supabase", name, bubble_id)
    return resp.data[0]["id"]


@app.route("/shift-sync", methods=["POST"])
def shift_sync():
    f = request.form
    shift_bubble_id = f.get("shift_bubble_id")
    nurse_bubble_id = f.get("nurse_bubble_id")
    date = f.get("date")
    start_time_num = f.get("start_time")
    end_time_num = f.get("end_time")
    status = f.get("status", "confirmed")
    recurring = f.get("recurring", "").strip().lower() in ("true", "yes")
    # Only sent when staff chose it; otherwise an existing series keeps its own frequency (new ones are weekly).
    frequency = (f.get("frequency") or "").strip().lower()
    if frequency not in ("weekly", "fortnightly", "monthly"):
        frequency = None
    facility_slug = f.get("facility_slug") or None
    participant_bubble_id = f.get("participant_bubble_id") or None

    if not (shift_bubble_id and nurse_bubble_id and date
            and start_time_num and end_time_num):
        return jsonify({"error": "missing required field"}), 400

    try:
        start_hhmm = num_to_hhmm(start_time_num)
        end_hhmm = num_to_hhmm(end_time_num)
    except (TypeError, ValueError):
        return jsonify({"error": "start_time/end_time must be numeric (e.g. 900)"}), 400

    shift_type = shift_type_from_start(start_time_num)

    nurse_id = db.nurse_id_by_bubble(nurse_bubble_id)
    if not nurse_id:
        return jsonify({"error": f"unknown nurse_bubble_id {nurse_bubble_id}"}), 404

    facility_id = db.facility_id_by_slug(facility_slug) if facility_slug else None
    participant_id = (ensure_participant(participant_bubble_id)
                      if participant_bubble_id else None)
    if not facility_id and not participant_id:
        return jsonify({"error": "must supply facility_slug or participant_bubble_id "
                                 "(or the participant could not be found in Bubble)"}), 400

    # Is this an EDIT of a shift that already belongs to a weekly series?
    existing_shift = db.get_shift_by_bubble_id(shift_bubble_id)
    existing_tid = (existing_shift or {}).get("recurring_template_id")

    recurring_template_id = None
    template_note = None
    if recurring and participant_id:
        try:
            day_of_week = datetime.strptime(date, "%Y-%m-%d").weekday()
        except ValueError:
            return jsonify({"error": f"bad date {date}"}), 400
        nurse = db.get_nurse(nurse_id)
        optional = {
            "coordinator_bubble_id": f.get("coordinator_bubble_id") or None,
            "participant_address": f.get("participant_address") or None,
            "ndis_code_bubble_id": f.get("ndis_code_bubble_id") or None,
            "ndis_code_text": f.get("ndis_code_text") or None,
            "hours": _num(f.get("hours")),
            "rate": _num(f.get("rate")),
            "wage": _num(f.get("wage")),
            "revenue_rate": _num(f.get("revenue")),
            "frequency": frequency,
        }
        if existing_tid:
            # Edit of a shift already in a series: update THAT series in place
            # instead of creating a second one. Past-dated shifts are left out so a
            # correction to a worked shift (e.g. actual hours) can't change the
            # shifts that will be generated from now on.
            recurring_template_id = existing_tid
            today = datetime.now(ZoneInfo("Australia/Melbourne")).strftime("%Y-%m-%d")
            if date >= today:
                fields = {
                    "participant_id": participant_id,
                    "nurse_id": nurse_id,
                    "role": (nurse or {}).get("role", ""),
                    "day_of_week": day_of_week,
                    "start_time": start_hhmm,
                    "end_time": end_hhmm,
                    "end_crosses_midnight": int(end_time_num) >= 2400,
                    "start_crosses_midnight": int(start_time_num) >= 2400,
                }
                fields.update({k: v for k, v in optional.items() if v is not None})
                if not db.update_recurring_template(existing_tid, fields):
                    template_note = "series not updated: another series already matches"
            else:
                template_note = "past-dated shift: series left unchanged"
        else:
            recurring_template_id = db.find_or_create_recurring_template(
                participant_id=participant_id,
                nurse_id=nurse_id,
                role=(nurse or {}).get("role", ""),
                day_of_week=day_of_week,
                start_time=start_hhmm,
                end_time=end_hhmm,
                end_crosses_midnight=int(end_time_num) >= 2400,
                start_crosses_midnight=int(start_time_num) >= 2400,
                **optional,
            )
    elif existing_tid:
        # Edited with Recurring = no (or no participant): keep the shift linked to
        # its series and leave the series alone. Unlinking it would also make the
        # generator lose track of the series' last date and recreate a shift that
        # already exists.
        recurring_template_id = existing_tid

    start_ts, end_ts = build_timestamps(date, start_hhmm, end_hhmm)

    db.upsert_shift_from_push(
        bubble_shift_id=shift_bubble_id,
        nurse_id=nurse_id,
        date=date,
        shift_type=shift_type,
        start_time=start_ts,
        end_time=end_ts,
        status=status,
        facility_id=facility_id,
        participant_id=participant_id,
        recurring_template_id=recurring_template_id,
    )

    db.assign_availability(nurse_id, date, shift_type)
    avail_bubble_id = db.get_availability_bubble_id(nurse_id, date, shift_type)
    if avail_bubble_id:
        push_availability_to_bubble(avail_bubble_id, available=False)

    logger.info("Synced shift %s (nurse=%s %s %s)", shift_bubble_id, nurse_id, date, shift_type)
    return jsonify({"ok": True, "recurring_template_id": recurring_template_id,
                    "note": template_note})


@app.route("/shift-delete", methods=["POST"])
def shift_delete():
    """Called by Bubble when a shift is deleted (POST form field: shift_bubble_id).
    Removes the shift from Supabase and, if it belonged to a weekly series, stops that
    series (the template is switched to inactive, so nothing more is generated).
    Shifts already created in Bubble for later weeks are left alone."""
    shift_bubble_id = request.form.get("shift_bubble_id")
    if not shift_bubble_id:
        return jsonify({"error": "missing shift_bubble_id"}), 400

    existing = db.get_shift_by_bubble_id(shift_bubble_id)
    if not existing:
        logger.info("Delete for %s: not in Supabase, nothing to do", shift_bubble_id)
        return jsonify({"ok": True, "note": "shift not in Supabase"})

    template_id = existing.get("recurring_template_id")
    if template_id:
        db.deactivate_recurring_template(template_id)
        logger.info("Series %s stopped (shift %s deleted in Bubble)", template_id, shift_bubble_id)

    db.delete_shift(existing["id"])
    logger.info("Deleted shift %s from Supabase", shift_bubble_id)
    return jsonify({"ok": True, "series_stopped": bool(template_id)})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5001)))
