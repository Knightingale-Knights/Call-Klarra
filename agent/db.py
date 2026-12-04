"""
Data layer — thin wrappers around the Supabase functions we built.

The agent never writes raw SQL. It calls these helpers, which call the database
functions (get_candidate_pool, match_learned_decisions) and the call_events table.
Keeping DB access here means the agent code stays about *conversation and decisions*,
not query plumbing.

KLARRA_MODE
-----------
dev   — no real-world side effects. Writes blocked, all SMS/calls redirected to the
        dev phone, candidate pool replaced by a stand-in DevTest nurse.
mid   — real Supabase writes, real texts to FACILITIES and DEV PHONES only.
        Nurses are NEVER contacted: any number that isn't a dev tester or a
        registered facility phone is blocked here at the transport layer, so a
        mistake upstream still can't reach a nurse.
live  — full automation, nurses contacted directly.
"""

import os
import logging
from supabase import create_client, Client

logger = logging.getLogger("knightingale-agent.db")

# --- Safe mode ---
KLARRA_MODE = os.environ.get("KLARRA_MODE", "live").strip().strip('"').strip("'").lower()
DEV = KLARRA_MODE == "dev"
MID = KLARRA_MODE == "mid"


def _blocked(action: str) -> bool:
    """True if a write should be skipped because we're in dev mode.
    MID writes for real — the point of mid is genuine state, just no nurse contact."""
    if DEV:
        logger.warning("[DEV] blocked write: %s", action)
        return True
    return False


def pretty_date(d: str) -> str:
    """Format 'YYYY-MM-DD' as 'Sunday, June 21'. Returns input unchanged on failure."""
    from datetime import datetime
    try:
        dt = datetime.strptime(str(d)[:10], "%Y-%m-%d")
        return dt.strftime("%A, %B ") + str(dt.day)
    except Exception:
        return str(d)


def short_date(d: str) -> str:
    """Format 'YYYY-MM-DD' as 'Tue 28th'. Returns input unchanged on failure."""
    from datetime import datetime
    try:
        dt = datetime.strptime(str(d)[:10], "%Y-%m-%d")
        day = dt.day
        suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
        return dt.strftime("%a ") + f"{day}{suffix}"
    except Exception:
        return str(d)


def normalise_phone(raw: str | None) -> str | None:
    """Normalise an Australian number to E.164 (+61XXXXXXXXX).

    Twilio always sends and expects E.164, but Bubble stores numbers however they
    were typed ('0412 345 678', '0412345678'). Nurse YES/NO routing matches the
    Twilio 'From' string against nurses.phone exactly, so a mismatch in format means
    a reply silently fails to route. Everything written or looked up goes through
    here so both sides agree.

    Anything that doesn't look like an AU number is returned unchanged rather than
    mangled — bad data stays visibly bad instead of becoming a plausible wrong number.
    """
    if not raw:
        return raw
    digits = "".join(c for c in str(raw) if c.isdigit())
    if str(raw).strip().startswith("+"):
        return "+" + digits
    if len(digits) == 10 and digits.startswith("0"):        # 0412345678
        return "+61" + digits[1:]
    if len(digits) == 11 and digits.startswith("61"):       # 61412345678
        return "+" + digits
    if len(digits) == 9 and digits[0] in "2345789":         # 412345678
        return "+61" + digits
    return str(raw).strip()


_client: Client | None = None


def get_client() -> Client:
    """Lazily create one Supabase client, reused for the process lifetime."""
    global _client
    if _client is None:
        url = os.environ["SUPABASE_URL"]
        key = os.environ["SUPABASE_SERVICE_KEY"]
        _client = create_client(url, key)
        logger.info("Supabase client initialised (KLARRA_MODE=%s)", KLARRA_MODE)
    return _client


def _get_or_create_dev_nurse(role: str) -> dict | None:
    """Dev-only: find (or create) a real nurses-table row keyed on KLARRA_DEV_PHONE,
    so the hardcoded stand-in candidate has a genuine nurse_id — satisfies real
    foreign key constraints (e.g. sms_nurse_offers.nurse_id) instead of a fake
    sentinel that only worked for update-based writes."""
    dev_phone = normalise_phone(os.environ.get("KLARRA_DEV_PHONE"))
    if not dev_phone:
        return None
    client = get_client()
    existing = (
        client.table("nurses").select("id, first_name, role")
        .eq("phone", dev_phone).limit(1).execute()
    )
    if existing.data:
        row = existing.data[0]
        if row.get("role") != role:
            client.table("nurses").update({"role": role}).eq("id", row["id"]).execute()
            row["role"] = role
        return row
    logger.info("[DEV] creating stand-in dev nurse for %s", dev_phone)
    resp = client.table("nurses").insert({
        "first_name": "DevTest",
        "last_name": "Nurse",
        "phone": dev_phone,
        "role": role,
    }).execute()
    return resp.data[0]


def get_candidate_pool(facility_slug: str, date: str, shift_type: str, role: str) -> list[dict]:
    """
    Return the eligible nurse pool for a shift, with decision attributes computed live.
    Hard filters (approved + available + correct role) are already applied inside the
    database function — every nurse returned is a valid option.

    Dev mode: always returns a single stand-in nurse using KLARRA_DEV_PHONE — backed by
    a real nurses-table row (found or auto-created via _get_or_create_dev_nurse), so it
    satisfies real foreign key constraints, regardless of what's actually in Supabase
    for approvals/availability.

    Mid mode: returns the REAL pool — mid needs a genuine top-ranked nurse to name to
    the facility. Nurses still aren't contacted (see send_sms / place_alert_call).
    """
    if DEV:
        dev_nurse = _get_or_create_dev_nurse(role)
        if dev_nurse:
            logger.info("[DEV] using stand-in nurse pool (nurse_id=%s)", dev_nurse["id"])
            return [{
                "nurse_id": dev_nurse["id"],
                "first_name": dev_nurse.get("first_name") or "DevTest",
                "phone": os.environ.get("KLARRA_DEV_PHONE"),
                "role": role,
                "reliability": 100,
            }]

    client = get_client()
    resp = client.rpc(
        "get_candidate_pool",
        {
            "p_facility_slug": facility_slug,
            "p_date": date,
            "p_shift_type": shift_type,
            "p_role": role,
        },
    ).execute()
    return resp.data or []


def match_learned_decisions(embedding: list[float], limit: int = 3) -> list[dict]:
    """
    Find prior rulings semantically similar to the current situation.
    Returns nearest matches with a 0–1 similarity score. Empty list = no precedent.
    """
    client = get_client()
    resp = client.rpc(
        "match_learned_decisions",
        {"p_embedding": embedding, "p_limit": limit},
    ).execute()
    return resp.data or []


def record_call_event(nurse_id: int, outcome: str, facility_id: int | None = None,
                      shift_date: str | None = None) -> None:
    """
    Log a call outcome to call_events. This is what feeds the reliability score, and
    also serves as the audit trail of who was called and what happened.
    Valid outcomes: accepted, declined, no_answer, completed, no_show, cancelled.
    """
    if _blocked(f"record_call_event nurse={nurse_id} {outcome}"):
        return
    client = get_client()
    client.table("call_events").insert({
        "nurse_id": nurse_id,
        "outcome": outcome,
        "facility_id": facility_id,
        "shift_date": shift_date,
    }).execute()
    logger.info("Recorded call event: nurse %s -> %s", nurse_id, outcome)


# --- Embeddings + saving rulings (Step 13: the learning loop) ---

import openai as openai_sdk  # the official OpenAI client, for embeddings

_openai_client = None


def _get_openai():
    global _openai_client
    if _openai_client is None:
        _openai_client = openai_sdk.OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    return _openai_client


def embed_situation(text: str) -> list[float]:
    """
    Turn a plain-language situation description into a 1536-dim vector using
    text-embedding-3-small. This is the 'meaning fingerprint' used to find similar
    past rulings (and to store new ones).
    """
    resp = _get_openai().embeddings.create(
        model="text-embedding-3-small",
        input=text,
    )
    return resp.data[0].embedding


def insert_learned_decision(situation_text: str, ruling: str,
                            tags: dict | None = None) -> None:
    """
    Save a ruling Paul has given on a tricky situation, with its embedding, so the
    agent can reason from it next time. This is the ONLY place the agent 'learns' —
    and every row traces back to a real decision Paul made.
    """
    if _blocked(f"insert_learned_decision {situation_text[:40]}"):
        return
    client = get_client()
    embedding = embed_situation(situation_text)
    client.table("learned_decisions").insert({
        "situation_text": situation_text,
        "embedding": embedding,
        "ruling": ruling,
        "tags": tags or {},
    }).execute()
    logger.info("Saved learned decision: %s", situation_text[:60])


# --- Role escalation ---------------------------------------------------------
# If nobody at the requested level takes a shift, Klarra works UP the ladder:
# a PCA shift can be covered by an EN, and an EN shift by an RN. It never works
# down (an RN shift is never offered to a PCA), and DSW sits outside the ladder
# entirely — disability support is a separate stream, not a lower rung of aged care.
#
# Escalating usually means a higher billing rate, so the orchestrators only move to
# the next tier once everyone at the current tier has declined or not replied, and
# they text the admins when they do.
ROLE_ESCALATION = {
    "PCA": ["PCA", "EN", "RN"],
    "EN": ["EN", "RN"],
    "RN": ["RN"],
    "DSW": ["DSW"],
}


def escalation_ladder(role: str) -> list[str]:
    """Roles to try, in order, for a shift requested at `role`. Unknown roles get
    themselves only — never guess an escalation path we haven't defined."""
    return ROLE_ESCALATION.get((role or "").strip().upper(), [role])


# --- Facility identification by caller number (Step 15) ---

def list_facilities() -> list[dict]:
    """All facilities (id, name, slug) — used to let a caller name a different
    destination facility (e.g. Collins booking on behalf of another site)."""
    client = get_client()
    r = client.table("facilities").select("id, name, slug").execute()
    return r.data or []


def find_facility_by_name(name: str | None) -> dict | None:
    """Fuzzy-match a typed site name against real facilities, excluding Collins
    (head office, never itself a shift site) — same idea as main.py's voice-flow
    target_facility_slug matching, but for SMS free text."""
    if not name:
        return None
    client = get_client()
    resp = client.table("facilities").select("id, name, slug, complexity, address").execute()
    candidates = [f for f in (resp.data or []) if f["slug"] != "collins"]
    needle = name.lower().strip()

    for f in candidates:
        if needle == f["slug"].lower() or needle == f["name"].lower():
            return f
    for f in candidates:
        if needle in f["name"].lower() or needle in f["slug"].lower().replace("_", " "):
            return f
    import difflib
    by_name = {f["name"].lower(): f for f in candidates}
    match = difflib.get_close_matches(needle, by_name.keys(), n=1, cutoff=0.6)
    if match:
        return by_name[match[0]]
    return None


def facility_by_phone(phone: str) -> dict | None:
    """
    Look up which facility a phone number belongs to, via facility_phones.
    Returns the facility row (id, name, slug, complexity) or None if the number
    is not known. A facility may have many numbers; any of them resolves here.
    """
    client = get_client()
    resp = (
        client.table("facility_phones")
        .select("facility_id, facilities(id, name, slug, complexity)")
        .eq("phone", normalise_phone(phone))
        .limit(1)
        .execute()
    )
    if not resp.data:
        return None
    row = resp.data[0]
    return row.get("facilities")


def first_facility() -> dict | None:
    """Dev helper: return any one facility, used as a stand-in for unknown callers."""
    client = get_client()
    resp = client.table("facilities").select("id, name, slug, complexity").limit(1).execute()
    return resp.data[0] if resp.data else None


# --- Afterhours unknown-caller threads ---

def get_afterhours_thread(phone: str) -> dict | None:
    client = get_client()
    r = client.table("afterhours_threads").select("*").eq("phone", phone).limit(1).execute()
    return r.data[0] if r.data else None


def save_afterhours_thread(phone: str, messages: list, done: bool = False,
                           summarised: bool = False) -> None:
    """Upsert the running transcript for an unknown caller."""
    client = get_client()
    client.table("afterhours_threads").upsert({
        "phone": phone,
        "messages": messages,
        "done": done,
        "summarised": summarised,
        "updated_at": "now()",
    }).execute()


# --- Shift request queue (Step C: inbound intake -> orchestrator handoff) ---

def create_shift_request(facility_id: int | None, callback_number: str,
                         date: str, shift_type: str, role: str,
                         source: str = "voice",
                         start_time: str | None = None,
                         end_time: str | None = None) -> int:
    client = get_client()
    resp = client.table("shift_requests").insert({
        "facility_id": facility_id,
        "facility_callback_number": callback_number,
        "date": date,
        "shift_type": shift_type,
        "role": role,
        "status": "pending",
        "source": source,
        "start_time": start_time,
        "end_time": end_time,
    }).execute()
    new_id = resp.data[0]["id"]
    logger.info("Created shift_request %s (%s %s %s)", new_id, date, shift_type, role)
    return new_id


def save_pending_requests(phone: str, requests_list: list) -> None:
    """Hold a facility's parsed-but-incomplete requests until they answer a follow-up."""
    get_client().table("facility_pending_requests").upsert({
        "phone": phone,
        "requests": requests_list,
        "created_at": "now()",
    }).execute()


def get_pending_requests(phone: str, max_age_minutes: int = 120) -> list | None:
    """Pending requests for this number, or None if none or older than max_age_minutes."""
    from datetime import datetime, timedelta, timezone
    r = (get_client().table("facility_pending_requests").select("*")
         .eq("phone", phone).limit(1).execute())
    if not r.data:
        return None
    row = r.data[0]
    created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
    if datetime.now(timezone.utc) - created > timedelta(minutes=max_age_minutes):
        clear_pending_requests(phone)
        return None
    return row["requests"]


def clear_pending_requests(phone: str) -> None:
    get_client().table("facility_pending_requests").delete().eq("phone", phone).execute()


# --- Orchestrator queue helpers (Step E) ---

def claim_next_request() -> dict | None:
    """
    Grab the oldest pending VOICE-lane shift request and mark it 'working' so no
    other worker picks it up. SMS-sourced requests are claimed separately by
    claim_next_sms_request() so the two orchestrators never race on the same row.
    Returns the request (joined with facility slug/name) or None.
    """
    client = get_client()
    pending = (
        client.table("shift_requests")
        .select("*, facilities(slug, name, complexity)")
        .eq("status", "pending")
        .neq("source", "sms")
        .order("created_at")
        .limit(1)
        .execute()
    )
    if not pending.data:
        return None
    req = pending.data[0]
    if _blocked(f"claim_next_request mark working id={req['id']}"):
        return req
    client.table("shift_requests").update(
        {"status": "working", "updated_at": "now()"}
    ).eq("id", req["id"]).execute()
    return req


def assign_availability(nurse_id: int, date: str, shift_type: str) -> bool:
    """Conditionally flip this nurse's availability row to 'assigned' for date+shift —
    ONLY if it's still 'pending'. Returns True if this call won the race, False if
    someone already took it (or no row exists)."""
    client = get_client()
    resp = (
        client.table("availability")
        .update({"status": "assigned"})
        .eq("nurse_id", nurse_id).eq("date", date).eq("shift_type", shift_type)
        .eq("status", "pending")
        .execute()
    )
    won = bool(resp.data)
    logger.info("assign_availability nurse=%s %s %s -> %s", nurse_id, date, shift_type, won)
    return won


def next_rotation() -> int:
    """Atomically increment the global rotation counter and return its new value."""
    client = get_client()
    resp = client.rpc("increment_rotation_counter").execute()
    return resp.data


def mark_request_filled(request_id: int, nurse_id: int) -> None:
    if _blocked(f"mark_request_filled id={request_id} nurse={nurse_id}"):
        return
    client = get_client()
    client.table("shift_requests").update(
        {"status": "filled", "filled_by_nurse_id": nurse_id, "updated_at": "now()"}
    ).eq("id", request_id).execute()
    logger.info("Request %s filled by nurse %s", request_id, nurse_id)


def mark_request_unfilled(request_id: int) -> None:
    if _blocked(f"mark_request_unfilled id={request_id}"):
        return
    client = get_client()
    client.table("shift_requests").update(
        {"status": "unfilled", "updated_at": "now()"}
    ).eq("id", request_id).execute()
    logger.info("Request %s unfilled — no nurse found", request_id)


def mark_request_done_dev(request_id: int) -> None:
    """Dev-only: mark a test request done so the orchestrator won't re-claim and
    re-call. Bypasses the write guard ON PURPOSE — only runs when DEV is true."""
    if not DEV:
        return
    client = get_client()
    client.table("shift_requests").update(
        {"status": "dev_done", "updated_at": "now()"}
    ).eq("id", request_id).execute()
    logger.info("[DEV] request %s marked dev_done", request_id)


def mark_request_status(request_id: int, status: str) -> None:
    """Set an arbitrary status on a shift request — used by mid mode to park a row as
    'mid_handoff' so it isn't re-claimed while it's being filled manually."""
    client = get_client()
    client.table("shift_requests").update(
        {"status": status, "updated_at": "now()"}
    ).eq("id", request_id).execute()
    logger.info("Request %s status -> %s", request_id, status)


def set_dev_outcome(request_id: int, outcome: str) -> None:
    """Dev-only: store the nurse's outcome on the request row so the orchestrator
    can read it back and reply accurately. Bypasses the guard on purpose."""
    if not DEV:
        return
    client = get_client()
    client.table("shift_requests").update(
        {"status": f"dev_{outcome}", "updated_at": "now()"}
    ).eq("id", request_id).execute()
    logger.info("[DEV] request %s outcome -> %s", request_id, outcome)


def get_dev_outcome(request_id: int) -> str | None:
    """Dev-only: read back the stored outcome (accepted/declined) if present."""
    client = get_client()
    r = (client.table("shift_requests").select("status")
         .eq("id", request_id).limit(1).execute())
    if not r.data:
        return None
    st = r.data[0]["status"]
    if st in ("dev_accepted", "dev_declined"):
        return st.removeprefix("dev_")
    return None


def set_awaiting_approval(request_id: int, nurse_id: int, nurse_name: str,
                          reason: str) -> None:
    """Park a request pending Paul's YES/NO. Stores the chosen nurse + reason.
    Allowed in dev too (it's how the gate is tested)."""
    client = get_client()
    client.table("shift_requests").update({
        "status": "awaiting_approval",
        "approval_nurse_id": nurse_id,
        "approval_nurse_name": nurse_name,
        "approval_reason": reason,
        "updated_at": "now()",
    }).eq("id", request_id).execute()
    logger.info("Request %s awaiting approval (nurse %s)", request_id, nurse_name)


def get_awaiting_approval() -> dict | None:
    """Return the most recent request parked awaiting approval, with facility join."""
    client = get_client()
    r = (client.table("shift_requests")
         .select("*, facilities(slug, name, complexity)")
         .eq("status", "awaiting_approval")
         .order("updated_at", desc=True)
         .limit(1)
         .execute())
    return r.data[0] if r.data else None


def resolve_approval(request_id: int, approved: bool, nurse_id: int | None) -> None:
    """Apply Paul's decision: approved -> filled, else unfilled."""
    client = get_client()
    if approved:
        payload = {"status": "filled", "filled_by_nurse_id": nurse_id,
                   "updated_at": "now()"}
    else:
        payload = {"status": "unfilled", "updated_at": "now()"}
    client.table("shift_requests").update(payload).eq("id", request_id).execute()
    logger.info("Request %s approval resolved -> %s", request_id,
                "filled" if approved else "unfilled")


# --- SMS shift-state queue (SMS nurse-offer workflow) ---

def claim_next_sms_request() -> dict | None:
    """
    Grab the oldest pending SMS-lane shift request and mark it 'working'. Mirrors
    claim_next_request() but filtered to source='sms', so the SMS orchestrator and
    the voice orchestrator never claim the same row.

    Always marks 'working' for real, even in dev — this is a claim lock, not a
    real-world side effect. Leaving it blocked caused the same pending row to be
    re-claimed and reprocessed every poll cycle instead of just once.
    """
    client = get_client()
    pending = (
        client.table("shift_requests")
        .select("*, facilities(slug, name, complexity)")
        .eq("status", "pending")
        .eq("source", "sms")
        .order("created_at")
        .limit(1)
        .execute()
    )
    if not pending.data:
        return None
    req = pending.data[0]
    client.table("shift_requests").update(
        {"status": "working", "updated_at": "now()"}
    ).eq("id", req["id"]).execute()
    return req


def create_sms_offers(shift_request_id: int, ranked_pool: list[dict]) -> None:
    """
    Set up the SMS offer cascade for a shift request: one sms_shift_state header row
    (status='offering'), and one sms_nurse_offers row per ranked nurse (status='pending',
    in rank order starting at 1).

    Always writes for real, even in dev — these tables only track the SMS test/offer
    flow itself (not real nurses/facilities/shifts), so there's nothing to protect by
    blocking them; blocking them would just break dev testing entirely.

    Safe to call more than once for the same request. The header row is created only
    on the first call; later calls APPEND their nurses below the existing ones, which
    is how role escalation adds an EN tier under an exhausted PCA tier. Nurses already
    holding an offer for this request are skipped, so a re-run or an overlapping pool
    can't double-text anyone.
    """
    client = get_client()
    existing_state = (
        client.table("sms_shift_state")
        .select("shift_request_id")
        .eq("shift_request_id", shift_request_id)
        .limit(1)
        .execute()
    )
    if not existing_state.data:
        client.table("sms_shift_state").insert({
            "shift_request_id": shift_request_id,
            "status": "offering",
        }).execute()

    prior = (
        client.table("sms_nurse_offers")
        .select("nurse_id, rank_position")
        .eq("shift_request_id", shift_request_id)
        .execute()
    )
    already = {r["nurse_id"] for r in (prior.data or [])}
    next_rank = max((r["rank_position"] or 0) for r in prior.data) + 1 if prior.data else 1

    rows = []
    for n in ranked_pool:
        if n["nurse_id"] in already:
            continue
        rows.append({
            "shift_request_id": shift_request_id,
            "nurse_id": n["nurse_id"],
            "rank_position": next_rank,
            "status": "pending",
        })
        next_rank += 1
    if rows:
        client.table("sms_nurse_offers").insert(rows).execute()
    logger.info("SMS offer cascade for request %s: added %d nurses (%d already offered)",
                shift_request_id, len(rows), len(already))


def get_next_pending_offer(shift_request_id: int) -> dict | None:
    """Return the lowest rank_position offer still 'pending' for this request, or None
    if the pool is exhausted."""
    client = get_client()
    r = (
        client.table("sms_nurse_offers")
        .select("*, nurses(id, first_name, phone)")
        .eq("shift_request_id", shift_request_id)
        .eq("status", "pending")
        .order("rank_position")
        .limit(1)
        .execute()
    )
    return r.data[0] if r.data else None


def mark_offer(offer_id: str, status: str, **timestamps) -> None:
    """
    Update one sms_nurse_offers row's status, plus any of offered_at / alert_called_at /
    replied_at passed in timestamps (as ISO strings, or 'now()' literal).
    Valid status: pending, offered, alerted, accepted, declined, no_reply, skipped.
    Always writes for real, even in dev — see create_sms_offers.
    """
    client = get_client()
    payload = {"status": status, **timestamps}
    client.table("sms_nurse_offers").update(payload).eq("id", offer_id).execute()
    logger.info("Offer %s -> %s", offer_id, status)


def get_offer(offer_id: str) -> dict | None:
    """Read back a single sms_nurse_offers row by id — used to poll for a nurse's
    reply after an offer/alert without re-querying the whole pending list."""
    client = get_client()
    r = client.table("sms_nurse_offers").select("*").eq("id", offer_id).limit(1).execute()
    return r.data[0] if r.data else None


def get_sms_state(shift_request_id: int) -> dict | None:
    """Read the sms_shift_state header row for a shift request."""
    client = get_client()
    r = (client.table("sms_shift_state").select("*")
         .eq("shift_request_id", shift_request_id).limit(1).execute())
    return r.data[0] if r.data else None


def mark_sms_state(shift_request_id: int, status: str | None = None, **fields) -> None:
    """Update the sms_shift_state row for a shift request. Pass status and/or any of
    confirmed_nurse_id / admin_reminder_count / admin_notified_at / admin_approved_at.
    Always writes for real, even in dev — see create_sms_offers."""
    client = get_client()
    payload = {"updated_at": "now()", **fields}
    if status is not None:
        payload["status"] = status
    client.table("sms_shift_state").update(payload).eq(
        "shift_request_id", shift_request_id
    ).execute()
    logger.info("SMS state %s -> %s", shift_request_id, status)


def get_active_offer_by_phone(phone: str) -> dict | None:
    """Find this nurse's most recent unresolved (offered/alerted) SMS offer, if any —
    used by sms_webhook to route a YES/NO reply to the right offer row."""
    client = get_client()
    phone = normalise_phone(phone)
    nurse = client.table("nurses").select("id, first_name").eq("phone", phone).limit(1).execute()
    if not nurse.data:
        return None
    r = (
        client.table("sms_nurse_offers")
        .select("*, shift_requests(id, facility_id, facility_callback_number, date, shift_type, role, status)")
        .eq("nurse_id", nurse.data[0]["id"])
        .in_("status", ["offered", "alerted"])
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    )
    if not r.data:
        return None
    row = r.data[0]
    row["nurse_first_name"] = nurse.data[0]["first_name"]
    return row


def get_latest_offer_by_phone(phone: str) -> dict | None:
    """Most recent SMS offer sent to this nurse, regardless of status — used to give
    a sensible reply to a late YES/NO that arrived after the offer window closed,
    instead of falling through to the generic unrecognised-number message."""
    client = get_client()
    phone = normalise_phone(phone)
    nurse = client.table("nurses").select("id, first_name").eq("phone", phone).limit(1).execute()
    if not nurse.data:
        return None
    r = (
        client.table("sms_nurse_offers")
        .select("*, shift_requests(id, facility_id, facility_callback_number, date, shift_type, role, status)")
        .eq("nurse_id", nurse.data[0]["id"])
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    )
    if not r.data:
        return None
    row = r.data[0]
    row["nurse_first_name"] = nurse.data[0]["first_name"]
    return row


def get_nurse(nurse_id: int) -> dict | None:
    """Fetch one nurse row by id."""
    client = get_client()
    r = (client.table("nurses").select("id, first_name, last_name, phone, role")
         .eq("id", nurse_id).limit(1).execute())
    return r.data[0] if r.data else None


def nurse_bubble_id(nurse_id: int) -> str | None:
    """Look up a nurse's Bubble _id by their Supabase id — used when the generator
    needs to name the carer on a Shift object it's creating in Bubble."""
    client = get_client()
    r = (client.table("nurses").select("bubble_user_id")
         .eq("id", nurse_id).limit(1).execute())
    if not r.data:
        return None
    return r.data[0].get("bubble_user_id")


def carer_is_away(carer_bubble_id: str, date: str) -> bool:
    """True if the carer has told us they're away (holiday or sick) on this date, in the
    Knightingale app. Errors count as not away, so a shift is never left without its carer
    just because the check failed."""
    try:
        r = get_client().rpc("carer_is_away", {"carer_ext": carer_bubble_id, "on_day": date}).execute()
        return r.data is True
    except Exception:
        logger.exception("Away check failed for %s on %s", carer_bubble_id, date)
        return False


def claim_shift(shift_request_id: int, nurse_id: int, offer_id: str) -> bool:
    """Atomically award a shift to the nurse who just said YES.

    Offers are sent every ~40s but carers reply on their own schedule, so several
    people can have a live offer at once and a YES can arrive long after that
    candidate's turn has passed. Whoever replies first should get it — but only once.

    The guard is a conditional update on sms_shift_state: the row moves to 'claimed'
    only if it is still 'offering'. Postgres serialises that, so exactly one caller
    sees rows come back and everyone else loses cleanly. The offer row alone can't
    be the guard — two nurses hold two different offer rows and would both succeed.

    Returns True if this nurse won the shift.
    """
    client = get_client()
    won = (
        client.table("sms_shift_state")
        .update({"status": "claimed", "confirmed_nurse_id": nurse_id,
                 "updated_at": "now()"})
        .eq("shift_request_id", shift_request_id)
        .eq("status", "offering")
        .execute()
    )
    if not won.data:
        return False
    client.table("sms_nurse_offers").update(
        {"status": "accepted", "replied_at": "now()"}
    ).eq("id", offer_id).execute()
    logger.info("Nurse %s claimed request %s (offer %s)", nurse_id, shift_request_id, offer_id)
    return True


def skip_remaining_offers(shift_request_id: int, except_offer_id: str | None = None) -> None:
    """Close out every offer still pending/offered/alerted once the shift is claimed,
    so a nurse whose offer is still technically open doesn't get accepted later."""
    client = get_client()
    q = (client.table("sms_nurse_offers")
         .update({"status": "skipped"})
         .eq("shift_request_id", shift_request_id)
         .in_("status", ["pending", "offered", "alerted"]))
    if except_offer_id:
        q = q.neq("id", except_offer_id)
    q.execute()
    logger.info("Skipped remaining offers for request %s", shift_request_id)


def get_pending_admin_approval() -> dict | None:
    """Most recent sms_shift_state row awaiting Paul's OK, if any — used by
    sms_webhook to route his reply without mistaking it for a shift request."""
    client = get_client()
    r = (
        client.table("sms_shift_state")
        .select("*, shift_requests(id, facility_id, facility_callback_number, date, shift_type)")
        .eq("status", "pending_admin_approval")
        .order("admin_notified_at", desc=True)
        .limit(1)
        .execute()
    )
    return r.data[0] if r.data else None


# --- Availability lookup (ad hoc admin query) ---

def get_available_nurses(date: str, shift_type: str, role: str) -> list[dict]:
    """
    Carers of a given role who are free for a date + shift block (Morning/Afternoon/
    Night) — for Paul's "who can do X" query. Not tied to any facility or
    shift_request, and not ranked, just the eligible list. Excludes anyone with an
    existing shift that day in any block. Backed by the get_available_nurses()
    Supabase function.
    """
    client = get_client()
    resp = client.rpc(
        "get_available_nurses",
        {"p_date": date, "p_shift_type": shift_type, "p_role": role},
    ).execute()
    return resp.data or []


# --- Ad hoc single-nurse offers ---
# Separate from the ranked SMS cascade (sms_nurse_offers/sms_shift_state): Paul names
# one specific carer for a specific shift, Klarra texts only that carer, and there's
# no shift_request or ranking involved at all.

def display_phone(phone: str | None) -> str:
    """+61412345678 -> 0412 345 678 for showing to Paul."""
    digits = "".join(c for c in str(phone or "") if c.isdigit())
    if digits.startswith("61") and len(digits) == 11:
        digits = "0" + digits[2:]
    if len(digits) == 10:
        return f"{digits[:4]} {digits[4:7]} {digits[7:]}"
    return str(phone or "no number")


def nurse_label(n: dict) -> str:
    """'Maria Garcia (RN, 0412 345 321)': enough to tell two carers with one name apart."""
    detail = ", ".join(x for x in [(n.get("role") or "").strip(), display_phone(n.get("phone"))] if x)
    return f"{n['first_name']} {n['last_name']} ({detail})"


def find_nurse_by_name(name: str) -> tuple[dict | None, list[dict]]:
    """
    Fuzzy-match a typed carer name against nurses. Returns (nurse, candidates):
    exactly one is populated — a single confident match, or a short list when more
    than one carer plausibly matches (e.g. two carers named Maria), so the caller can
    ask Paul which one he means instead of guessing.

    A name can carry the end of the carer's phone number to tell same-named carers
    apart: 'Maria Garcia 321' (last 3 digits) or 'Maria Garcia 0412 345 321' (any
    number of trailing digits, 3 or more).
    """
    if not name:
        return None, []
    client = get_client()
    resp = client.table("nurses").select("id, first_name, last_name, phone, role").execute()
    all_nurses = resp.data or []

    import re
    digits = re.sub(r"\D", "", name)
    if len(digits) >= 3:
        letters = re.sub(r"[\d+()\-]", " ", name).lower().split()
        def digits_of(n):
            d = re.sub(r"\D", "", n.get("phone") or "")
            return d
        by_phone = [n for n in all_nurses if digits_of(n).endswith(digits[-9:] if len(digits) >= 9 else digits)]
        if letters:
            def name_ok(n):
                full = f"{n['first_name']} {n['last_name']}".lower()
                return all(w in full for w in letters)
            by_phone = [n for n in by_phone if name_ok(n)]
        if len(by_phone) == 1:
            return by_phone[0], []
        if len(by_phone) > 1:
            return None, by_phone
        return None, []

    needle = name.lower().strip()

    full_matches = [n for n in all_nurses
                    if f"{n['first_name']} {n['last_name']}".lower().strip() == needle]
    if len(full_matches) == 1:
        return full_matches[0], []
    if len(full_matches) > 1:
        return None, full_matches

    first_matches = [n for n in all_nurses if (n["first_name"] or "").lower().strip() == needle]
    if len(first_matches) == 1:
        return first_matches[0], []
    if len(first_matches) > 1:
        return None, first_matches

    import re
    import difflib

    def words(text: str) -> list[str]:
        return re.findall(r"[a-z]+", (text or "").lower())

    # Every word Paul typed appears in the carer's name ("nhi dao" -> "Quynh Nhi (Nhi) Dao").
    typed = words(needle)
    if typed:
        token_matches = [n for n in all_nurses
                         if set(typed) <= set(words(f"{n['first_name']} {n['last_name']}"))]
        if len(token_matches) == 1:
            return token_matches[0], []
        if len(token_matches) > 1:
            return None, token_matches

    # Typos ("suhkpreet kaur"): take the closest name if it is clearly the best.
    by_full = {" ".join(words(f"{n['first_name']} {n['last_name']}")): n for n in all_nurses}
    clean = " ".join(typed)
    scored = sorted(((difflib.SequenceMatcher(None, clean, k).ratio(), k) for k in by_full),
                    reverse=True)
    if scored and scored[0][0] >= 0.8 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.1):
        return by_full[scored[0][1]], []
    close = [k for r, k in scored[:3] if r >= 0.6]
    if len(close) == 1:
        return by_full[close[0]], []
    if len(close) > 1:
        return None, [by_full[c] for c in close]

    return None, []


def create_adhoc_offer(nurse_id: int, facility_id: int | None, facility_name: str,
                       date: str, shift_type: str, message: str) -> str:
    """Log a targeted single-nurse offer and return its id."""
    client = get_client()
    resp = client.table("sms_adhoc_offers").insert({
        "nurse_id": nurse_id,
        "facility_id": facility_id,
        "facility_name": facility_name,
        "date": date,
        "shift_type": shift_type,
        "message": message,
        "status": "offered",
        "offered_at": "now()",
    }).execute()
    return resp.data[0]["id"]


def mark_adhoc_offer(offer_id: str, status: str | None = None, **fields) -> None:
    """Update an ad hoc offer's status and/or any of replied_at / timeout_alerted."""
    client = get_client()
    payload = {**fields}
    if status is not None:
        payload["status"] = status
    client.table("sms_adhoc_offers").update(payload).eq("id", offer_id).execute()
    logger.info("Adhoc offer %s -> %s", offer_id, status)


def get_active_adhoc_offer_by_phone(phone: str) -> dict | None:
    """This nurse's most recent unanswered ad hoc offer, if any — used to route a
    YES/NO reply. Stays 'active' indefinitely until answered, so a reply long after
    the 15-min timeout alert still lands here."""
    client = get_client()
    phone = normalise_phone(phone)
    nurse = client.table("nurses").select("id, first_name").eq("phone", phone).limit(1).execute()
    if not nurse.data:
        return None
    r = (
        client.table("sms_adhoc_offers")
        .select("*, nurses(id, first_name)")
        .eq("nurse_id", nurse.data[0]["id"])
        .eq("status", "offered")
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    )
    return r.data[0] if r.data else None


def get_adhoc_offers_needing_timeout_alert(minutes: int = 15) -> list[dict]:
    """Ad hoc offers still unanswered `minutes` after being sent, not yet flagged to
    Paul. The orchestrator polls this to send the one-off 'no response yet' alert;
    the offer itself stays open so a later reply is still caught and reported."""
    from datetime import datetime, timedelta, timezone
    client = get_client()
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    r = (
        client.table("sms_adhoc_offers")
        .select("*, nurses(first_name)")
        .eq("status", "offered")
        .eq("timeout_alerted", False)
        .lte("offered_at", cutoff)
        .execute()
    )
    return r.data or []


# --- SMS sending (Twilio) ---

def dev_testers() -> set:
    """Recognised tester numbers in dev/mid (comma-separated KLARRA_DEV_PHONES,
    plus the primary KLARRA_DEV_PHONE)."""
    raw = os.environ.get("KLARRA_DEV_PHONES", "")
    s = {normalise_phone(p.strip()) for p in raw.split(",") if p.strip()}
    primary = normalise_phone(os.environ.get("KLARRA_DEV_PHONE"))
    if primary:
        s.add(primary)
    return s


_facility_phone_cache: set | None = None


def facility_phone_numbers(refresh: bool = False) -> set:
    """Every number registered in facility_phones. Cached for the process lifetime
    (refresh=True re-reads). Used by the mid-mode transport guard."""
    global _facility_phone_cache
    if _facility_phone_cache is None or refresh:
        try:
            client = get_client()
            r = client.table("facility_phones").select("phone").execute()
            _facility_phone_cache = {normalise_phone(row["phone"])
                                     for row in (r.data or []) if row.get("phone")}
        except Exception:
            logger.exception("Could not load facility phone numbers")
            return set()
    return _facility_phone_cache


def _mid_allows(to: str) -> bool:
    """MID transport guard: only dev testers and registered facility numbers may be
    contacted. Everything else — most importantly nurses — is blocked here, so a
    mistake upstream still can't reach a nurse."""
    to = normalise_phone(to)
    if to in dev_testers():
        return True
    if to in facility_phone_numbers():
        return True
    return to in facility_phone_numbers(refresh=True)  # number added since boot


def send_sms(to: str, body: str) -> None:
    """Send an SMS via Twilio.
    dev  — allow sends to known testers; redirect anything else to the primary dev phone.
    mid  — allow testers and registered facility numbers; BLOCK everything else (nurses).
    live — send as addressed."""
    to = normalise_phone(to)
    if DEV and to not in dev_testers():
        dev_to = os.environ.get("KLARRA_DEV_PHONE")
        if not dev_to:
            logger.warning("[DEV] blocked SMS to %s: %s", to, body[:60])
            return
        logger.warning("[DEV] redirect SMS %s -> %s", to, dev_to)
        to = dev_to
    elif MID and not _mid_allows(to):
        logger.warning("[MID] blocked SMS to non-facility/non-tester number %s: %s",
                       to, body[:60])
        return
    from twilio.rest import Client as TwilioClient
    tw = TwilioClient(os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"])
    tw.messages.create(to=to, from_=os.environ["TWILIO_PHONE_NUMBER"], body=body)
    logger.info("Sent SMS to %s", to)


def place_alert_call(to: str) -> None:
    """Place a short alert call via Twilio that hangs up immediately once answered —
    a ring-based nudge to check the SMS offer just sent. Same mode rules as send_sms."""
    to = normalise_phone(to)
    if DEV and to not in dev_testers():
        dev_to = os.environ.get("KLARRA_DEV_PHONE")
        if not dev_to:
            logger.warning("[DEV] blocked alert call to %s", to)
            return
        logger.warning("[DEV] redirect alert call %s -> %s", to, dev_to)
        to = dev_to
    elif MID and not _mid_allows(to):
        logger.warning("[MID] blocked alert call to non-facility/non-tester number %s", to)
        return
    from twilio.rest import Client as TwilioClient
    tw = TwilioClient(os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"])
    tw.calls.create(
        to=to,
        from_=os.environ["TWILIO_PHONE_NUMBER"],
        twiml="<Response><Hangup/></Response>",
    )
    logger.info("Placed alert call to %s", to)


# --- Bubble sync helpers ---

FACILITY_NAME_TO_SLUG = {
    "Mclean Lodge": "mclean_lodge",
    "Williamstown Hostel": "williamstown",
    "Ron Conn": "ron_con",
    "Angus Martin": "angus_martin",
    "Port Melbourne": "port_melbourne",
    "Eunice Seddon": "eunice_seddon",
}


def upsert_nurse(bubble_id: str, first_name: str, last_name: str, phone: str,
                 role: str, address: str | None) -> int:
    """Insert or update a nurse keyed by their Bubble _id. Returns nurse id."""
    if _blocked(f"upsert_nurse {bubble_id}"):
        return -1
    client = get_client()
    existing = client.table("nurses").select("id").eq("bubble_user_id", bubble_id).limit(1).execute()
    payload = {
        # Bubble names often carry stray spaces ("Isaac "), which broke exact name
        # matches in Klarra's lookups, so always store them trimmed.
        "first_name": " ".join((first_name or "").split()),
        "last_name": " ".join((last_name or "").split()),
        "phone": normalise_phone(phone),
        "role": role, "address": address, "bubble_user_id": bubble_id,
        # Only called for carers with active=yes AND account status=yes in Bubble, so
        # this re-activates anyone switched back on there.
        "active": True,
    }
    if existing.data:
        nid = existing.data[0]["id"]
        client.table("nurses").update(payload).eq("id", nid).execute()
        return nid
    resp = client.table("nurses").insert(payload).execute()
    return resp.data[0]["id"]


def deactivate_nurse_by_bubble(bubble_id: str) -> bool:
    """Mark a carer inactive (nurses.active=false) by Bubble _id, so they are never
    offered shifts. Rows are kept for history. Returns True if a row was changed."""
    if _blocked(f"deactivate_nurse_by_bubble {bubble_id}"):
        return False
    client = get_client()
    r = (client.table("nurses").update({"active": False})
         .eq("bubble_user_id", bubble_id).eq("active", True).execute())
    return bool(r.data)


def set_nurse_approvals(nurse_id: int, slugs: list[str]) -> None:
    """Replace a nurse's facility approvals with the given slugs."""
    if _blocked(f"set_nurse_approvals nurse={nurse_id}"):
        return
    client = get_client()
    # clear existing
    client.table("nurse_facility_approvals").delete().eq("nurse_id", nurse_id).execute()
    for slug in slugs:
        fac = client.table("facilities").select("id").eq("slug", slug).limit(1).execute()
        if fac.data:
            client.table("nurse_facility_approvals").insert({
                "nurse_id": nurse_id, "facility_id": fac.data[0]["id"],
            }).execute()


def nurse_id_by_bubble(bubble_id: str) -> int | None:
    client = get_client()
    r = client.table("nurses").select("id").eq("bubble_user_id", bubble_id).limit(1).execute()
    return r.data[0]["id"] if r.data else None


def participant_id_by_bubble(bubble_id: str) -> int | None:
    """Look up a participant's Supabase id by their Bubble _id."""
    client = get_client()
    r = client.table("participants").select("id").eq("bubble_id", bubble_id).limit(1).execute()
    return r.data[0]["id"] if r.data else None


def participant_bubble_id(participant_id: int) -> str | None:
    """Look up a participant's Bubble _id by their Supabase id — used when the
    generator needs to name the participant on a Shift object it's creating in
    Bubble."""
    client = get_client()
    r = (client.table("participants").select("bubble_id")
         .eq("id", participant_id).limit(1).execute())
    if not r.data:
        return None
    return r.data[0].get("bubble_id")


def upsert_availability(nurse_id: int, date: str, shift_type: str, bubble_id: str | None = None) -> None:
    """Insert availability if not already present (unique on nurse+date+shift).
    If it already exists, backfill bubble_id when missing."""
    if _blocked(f"upsert_availability nurse={nurse_id} {date}"):
        return
    client = get_client()
    existing = (client.table("availability").select("id,bubble_id")
                .eq("nurse_id", nurse_id).eq("date", date)
                .eq("shift_type", shift_type).limit(1).execute())
    if existing.data:
        row = existing.data[0]
        if bubble_id and not row.get("bubble_id"):
            client.table("availability").update({"bubble_id": bubble_id}).eq("id", row["id"]).execute()
        return
    client.table("availability").insert({
        "nurse_id": nurse_id, "date": date, "shift_type": shift_type, "status": "pending",
        "bubble_id": bubble_id,
    }).execute()


def get_availability_bubble_id(nurse_id: int, date: str, shift_type: str) -> str | None:
    """Look up the Bubble _id stored against this nurse's availability row, so a
    status change made here can be pushed back to that same Bubble record."""
    client = get_client()
    r = (client.table("availability").select("bubble_id")
         .eq("nurse_id", nurse_id).eq("date", date).eq("shift_type", shift_type)
         .limit(1).execute())
    if not r.data:
        return None
    return r.data[0].get("bubble_id")


# --- Shift history sync ---

LOCATION_ID_TO_SLUG = {
    "1714536331477x218496158382794920": "mclean_lodge",
    "1725011874725x652462711584855800": "williamstown",
    "1736306652404x854626961349243600": "ron_con",
    "1740520501450x744150619674484000": "angus_martin",
    "1743477412156x587548361481612400": "port_melbourne",
    "1764815902993x496620108715589700": "eunice_seddon",
}


def facility_id_by_slug(slug: str) -> int | None:
    client = get_client()
    r = client.table("facilities").select("id").eq("slug", slug).limit(1).execute()
    return r.data[0]["id"] if r.data else None


def upsert_shift(bubble_shift_id: str, nurse_id: int, facility_id: int,
                 date: str, shift_type: str, start_time: str, end_time: str,
                 status: str) -> None:
    """Insert a worked shift if not already present (keyed by bubble shift id stored
    nowhere yet — so we dedupe on nurse+facility+date+start).

    This is used by the nightly historical sync only. New shifts pushed live from
    Bubble on create/edit go through upsert_shift_from_push instead, which is keyed
    on bubble_shift_id and can update in place."""
    if _blocked(f"upsert_shift nurse={nurse_id} {date}"):
        return
    client = get_client()
    existing = (client.table("shifts").select("id")
                .eq("nurse_id", nurse_id).eq("facility_id", facility_id)
                .eq("date", date).eq("start_time", start_time).limit(1).execute())
    if existing.data:
        return
    client.table("shifts").insert({
        "nurse_id": nurse_id, "facility_id": facility_id, "date": date,
        "shift_type": shift_type, "start_time": start_time, "end_time": end_time,
        "status": status,
    }).execute()


def upsert_shift_from_push(bubble_shift_id: str, nurse_id: int, date: str,
                           shift_type: str, start_time: str, end_time: str,
                           status: str, facility_id: int | None = None,
                           participant_id: int | None = None,
                           recurring_template_id: int | None = None) -> None:
    """Insert or update a shift pushed live from Bubble on create/edit (one-off or
    recurring-generated), keyed on bubble_shift_id so an edited shift updates in
    place instead of creating a duplicate row."""
    if _blocked(f"upsert_shift_from_push {bubble_shift_id}"):
        return
    client = get_client()
    payload = {
        "nurse_id": nurse_id,
        "facility_id": facility_id,
        "participant_id": participant_id,
        "date": date,
        "shift_type": shift_type,
        "start_time": start_time,
        "end_time": end_time,
        "status": status,
        "bubble_shift_id": bubble_shift_id,
        "recurring_template_id": recurring_template_id,
    }
    existing = (client.table("shifts").select("id")
                .eq("bubble_shift_id", bubble_shift_id).limit(1).execute())
    if existing.data:
        client.table("shifts").update(payload).eq("id", existing.data[0]["id"]).execute()
    else:
        client.table("shifts").insert(payload).execute()
    logger.info("Upserted shift %s (nurse=%s, %s %s)", bubble_shift_id, nurse_id, date, shift_type)


# --- Recurring shift templates ---

def find_or_create_recurring_template(participant_id: int, nurse_id: int, role: str,
                                      day_of_week: int, start_time: str,
                                      end_time: str,
                                      coordinator_bubble_id: str | None = None,
                                      participant_address: str | None = None,
                                      ndis_code_bubble_id: str | None = None,
                                      ndis_code_text: str | None = None,
                                      hours: float | None = None,
                                      rate: float | None = None,
                                      frequency: str | None = None,
                                      wage: float | None = None,
                                      revenue_rate: float | None = None,
                                      end_crosses_midnight: bool = False,
                                      start_crosses_midnight: bool = False) -> int:
    """Return the id of an existing active template matching this participant,
    nurse, weekday and start time, or create one. Checking first keeps a shift
    edited twice (or a Bubble retry) from spawning duplicate templates.

    The billing/address fields (coordinator, address, NDIS code, hours, rate,
    wage, revenue) are captured once, on creation, from whatever the originating
    shift used — Paul confirmed these stay fixed for a given recurring shift, so
    they are never re-fetched or overwritten on later calls.

    end_crosses_midnight records whether the ORIGINAL Bubble end time used
    Bubble's >=2400 past-midnight convention (e.g. 2430 for 12:30am) rather than
    wrapping to 0030 — Paul wants this preserved exactly when the generator
    recreates the shift in Bubble each week, not silently converted to the
    wrapped form."""
    client = get_client()
    existing = (client.table("recurring_shift_templates").select("id")
                .eq("participant_id", participant_id).eq("nurse_id", nurse_id)
                .eq("day_of_week", day_of_week).eq("start_time", start_time)
                .eq("active", True).limit(1).execute())
    if existing.data:
        tid = existing.data[0]["id"]
        if frequency:
            client.table("recurring_shift_templates").update({"frequency": frequency}).eq("id", tid).execute()
        return tid
    resp = client.table("recurring_shift_templates").insert({
        "participant_id": participant_id,
        "nurse_id": nurse_id,
        "role": role,
        "day_of_week": day_of_week,
        "start_time": start_time,
        "end_time": end_time,
        "active": True,
        "coordinator_bubble_id": coordinator_bubble_id,
        "participant_address": participant_address,
        "ndis_code_bubble_id": ndis_code_bubble_id,
        "ndis_code_text": ndis_code_text,
        "hours": hours,
        "rate": rate,
        "wage": wage,
        "revenue_rate": revenue_rate,
        "end_crosses_midnight": end_crosses_midnight,
        "start_crosses_midnight": start_crosses_midnight,
        "frequency": frequency or "weekly",
    }).execute()
    new_id = resp.data[0]["id"]
    logger.info("Created recurring_shift_template %s (participant=%s nurse=%s day=%s)",
                new_id, participant_id, nurse_id, day_of_week)
    return new_id


def get_active_recurring_templates() -> list[dict]:
    """All active recurring templates, for the weekly generator to walk through."""
    client = get_client()
    r = client.table("recurring_shift_templates").select("*").eq("active", True).execute()
    return r.data or []


def shift_exists_for_template(recurring_template_id: int, date: str) -> bool:
    """True if this template already generated a shift for this date — the
    generator's dedup check so a re-run of the weekly job doesn't double-book."""
    client = get_client()
    r = (client.table("shifts").select("id")
         .eq("recurring_template_id", recurring_template_id).eq("date", date)
         .limit(1).execute())
    return bool(r.data)


def latest_shift_date_for_template(recurring_template_id: int) -> str | None:
    """Most recent date a shift was generated for this template — the generator
    always creates the NEXT one exactly 7 days after this, so the cadence is
    anchored to the actual shift history rather than to whatever day the cron
    happens to run on. Returns None only if the template has no shifts at all
    (shouldn't normally happen, since a template is created alongside the shift
    that triggered it)."""
    client = get_client()
    r = (client.table("shifts").select("date")
         .eq("recurring_template_id", recurring_template_id)
         .order("date", desc=True).limit(1).execute())
    return r.data[0]["date"] if r.data else None


# --- Duplicate shift review (SMS confirmation flow) ---

def find_duplicate_shift_pairs() -> list[tuple[dict, dict]]:
    """Any two FUTURE shifts sharing the same participant, date, start and end time,
    grouped in Python rather than SQL since the client library doesn't do
    GROUP BY/HAVING. Callers filter out pairs already queued via
    already_reviewed_shift_ids()."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Australia/Melbourne")).strftime("%Y-%m-%d")
    client = get_client()
    # Future-dated shifts only: texting "1" or "2" deletes a shift in Bubble, and
    # past shifts may already have been worked or invoiced.
    rows, start, page = [], 0, 1000
    while True:
        r = (client.table("shifts")
             .select("id, nurse_id, participant_id, date, start_time, end_time, "
                     "recurring_template_id, bubble_shift_id")
             .not_.is_("participant_id", "null")
             .gt("date", today)
             .order("id")
             .range(start, start + page - 1)
             .execute())
        batch = r.data or []
        rows.extend(batch)
        if len(batch) < page:
            break
        start += page
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        key = (row["participant_id"], row["date"], row["start_time"], row["end_time"])
        groups.setdefault(key, []).append(row)
    pairs = []
    for rows_in_group in groups.values():
        if len(rows_in_group) > 1:
            for i in range(len(rows_in_group) - 1):
                pairs.append((rows_in_group[i], rows_in_group[i + 1]))
    return pairs


def already_reviewed_shift_ids() -> set:
    """Every shift id that's already part of a duplicate_shift_reviews row
    (pending, sent, or resolved) — once a shift has been queued, don't flag it
    again even if it turns up in a new pair."""
    client = get_client()
    r = client.table("duplicate_shift_reviews").select("shift_1_id, shift_2_id").execute()
    ids = set()
    for row in (r.data or []):
        ids.add(row["shift_1_id"])
        ids.add(row["shift_2_id"])
    return ids


def create_duplicate_review(shift_1_id: int, shift_2_id: int) -> int:
    client = get_client()
    resp = client.table("duplicate_shift_reviews").insert({
        "shift_1_id": shift_1_id, "shift_2_id": shift_2_id, "status": "pending",
    }).execute()
    return resp.data[0]["id"]


def get_sent_duplicate_review() -> dict | None:
    """The one review currently awaiting Paul's 1/2 reply, if any — only one is
    ever 'sent' at a time, so a bare '1' or '2' is unambiguous."""
    client = get_client()
    r = (client.table("duplicate_shift_reviews").select("*")
         .eq("status", "sent").order("created_at").limit(1).execute())
    return r.data[0] if r.data else None


def get_next_pending_duplicate_review() -> dict | None:
    client = get_client()
    r = (client.table("duplicate_shift_reviews").select("*")
         .eq("status", "pending").order("created_at").limit(1).execute())
    return r.data[0] if r.data else None


def mark_duplicate_review_sent(review_id: int) -> None:
    client = get_client()
    client.table("duplicate_shift_reviews").update(
        {"status": "sent"}
    ).eq("id", review_id).execute()


def resolve_duplicate_review(review_id: int, kept_shift_id: int, deleted_shift_id: int) -> None:
    client = get_client()
    client.table("duplicate_shift_reviews").update({
        "status": "resolved",
        "kept_shift_id": kept_shift_id,
        "deleted_shift_id": deleted_shift_id,
    }).eq("id", review_id).execute()


def get_shift(shift_id: int) -> dict | None:
    client = get_client()
    r = client.table("shifts").select("*").eq("id", shift_id).limit(1).execute()
    return r.data[0] if r.data else None


def delete_shift(shift_id: int) -> None:
    client = get_client()
    client.table("shifts").delete().eq("id", shift_id).execute()


def deactivate_recurring_template(template_id: int) -> None:
    client = get_client()
    client.table("recurring_shift_templates").update(
        {"active": False}
    ).eq("id", template_id).execute()


def get_participant(participant_id: int) -> dict | None:
    client = get_client()
    r = client.table("participants").select("id, name").eq("id", participant_id).limit(1).execute()
    return r.data[0] if r.data else None


# --- Editing an existing recurring series ---

def get_shift_by_bubble_id(bubble_shift_id: str) -> dict | None:
    """The Supabase shift for a Bubble shift id, if we already have it - used to tell
    an EDIT of an existing shift apart from the creation of a new one."""
    client = get_client()
    r = (client.table("shifts").select("id, recurring_template_id")
         .eq("bubble_shift_id", bubble_shift_id).limit(1).execute())
    return r.data[0] if r.data else None


def update_recurring_template(template_id: int, fields: dict) -> bool:
    """Update an existing template in place (the shift's weekly series keeps its id).
    Skipped, returning False, if the new participant/carer/weekday/start time would
    match a DIFFERENT active template, because two identical series would generate
    duplicate shifts every week."""
    client = get_client()
    clash = (client.table("recurring_shift_templates").select("id")
             .eq("participant_id", fields["participant_id"])
             .eq("nurse_id", fields["nurse_id"])
             .eq("day_of_week", fields["day_of_week"])
             .eq("start_time", fields["start_time"])
             .eq("active", True).neq("id", template_id).limit(1).execute())
    if clash.data:
        logger.warning("Template %s not updated: template %s already covers that "
                       "participant, carer, weekday and start time",
                       template_id, clash.data[0]["id"])
        return False
    client.table("recurring_shift_templates").update(fields).eq("id", template_id).execute()
    logger.info("Updated recurring_shift_template %s", template_id)
    return True
