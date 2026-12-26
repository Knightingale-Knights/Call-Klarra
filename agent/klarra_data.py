"""
Read-only access to every table in Klarra's Supabase project, for her agents.

  query(sql)      run one SELECT (or WITH ... SELECT) through the klarra_query RPC.
                  The RPC runs as the klarra_reader role, which has SELECT only, so
                  nothing can be changed. 100 rows max, 8s timeout.
  schema_text()   a compact list of every table and column (cached for an hour),
                  given to Claude so it can write the SQL itself.
  TOOL            the Anthropic tool definition; call(args) runs it.

Tables added later are picked up automatically (default privileges + schema refresh).
"""

import json
import time
import logging

import db

logger = logging.getLogger("knightingale-data")

MAX_RESULT_CHARS = 8000
SCHEMA_TTL = 3600
HIDDEN_TYPES = {"vector", "tsvector"}
HIDDEN_COLUMNS = {"embedding", "search_vector"}

# Short notes so Claude knows what the main tables mean.
TABLE_NOTES = {
    "nurses": "carers (RN, EN, PCA, DSW). phone is E.164",
    "shifts": "rostered shifts. facility shifts have facility_id, NDIS shifts have participant_id. start_time/end_time are timestamptz (UTC), use AT TIME ZONE 'Australia/Melbourne'",
    "availability": "carer availability per date and block (Morning/Afternoon/Night); status assigned = booked",
    "facilities": "residential aged care sites",
    "participants": "NDIS participants (clients)",
    "users": "Bubble users export (carers and participants); quote column names with spaces",
    "recurring_shift_templates": "weekly recurring NDIS shifts. day_of_week 0=Monday",
    "progress_notes_search": "carers' progress notes per shift",
    "helpdesk_kb": "Klarra's saved answers taught by Paul",
    "helpdesk_messages": "SMS conversation log between Klarra and each carer",
    "helpdesk_questions": "each carer text and how it was handled (status: draft/pending = waiting on Paul, approved = Paul said yes, corrected = Paul gave a different answer, answered = Klarra didn't know and Paul answered, ack)",
    "helpdesk_topics": "VIEW, use this for Klarra's stats: per topic, mode (review = checks with Paul, auto = Klarra answers herself, never_auto), threshold, approved, corrected, approval_pct, approved_streak, auto_sent, auto_corrected, didnt_know, waiting_on_paul",
    "helpdesk_topic_settings": "each help desk topic's mode",
    "helpdesk_topic_stats": "old VIEW, use helpdesk_topics instead: per topic, how often Paul approved vs corrected Klarra's drafted replies, approval_pct, approved_streak since last correction, didnt_know",
    "health_profile": "participant health details (sensitive)",
    "risk_assessment": "participant risks (sensitive)",
    "home_safety": "participant home safety checklist",
    "daily_living": "participant preferences and daily living needs",
    "policy_chunks": "company policy documents, chunked",
    "sms_adhoc_offers": "shift offers Paul asked Klarra to text to carers",
    "shift_requests": "shift requests from facilities",
}

_schema_cache: tuple[float, str] | None = None


def query(sql: str):
    """Run one read-only query. Returns a list of rows, or {'error': ...}."""
    sql = (sql or "").strip().rstrip(";").strip()
    try:
        r = db.get_client().rpc("klarra_query", {"q": sql}).execute()
    except Exception as e:
        msg = getattr(e, "message", None) or str(e)
        logger.warning("klarra_query failed: %s | %s", msg, sql)
        return {"error": msg[:500]}
    rows = r.data if isinstance(r.data, list) else (r.data or [])
    for row in rows:
        if isinstance(row, dict):
            for k in list(row):
                if k in HIDDEN_COLUMNS:
                    row.pop(k)
    return rows


def schema_text() -> str:
    global _schema_cache
    if _schema_cache and time.time() - _schema_cache[0] < SCHEMA_TTL:
        return _schema_cache[1]
    hidden_types = ", ".join(f"'{t}'" for t in HIDDEN_TYPES)
    hidden_cols = ", ".join(f"'{c}'" for c in HIDDEN_COLUMNS)
    rows = query(
        "select table_name, string_agg(column_name || ' ' || "
        "case when data_type = 'USER-DEFINED' then udt_name "
        "when data_type = 'ARRAY' then 'array' else data_type end, ', ' "
        "order by ordinal_position) as cols "
        "from information_schema.columns where table_schema = 'public' "
        f"and udt_name not in ({hidden_types}) and column_name not in ({hidden_cols}) "
        "group by table_name order by table_name"
    )
    if isinstance(rows, dict):
        return _schema_cache[1] if _schema_cache else ""
    lines = []
    for r in rows:
        t = r["table_name"]
        note = f"  ({TABLE_NOTES[t]})" if t in TABLE_NOTES else ""
        lines.append(f"{t}{note}: {r['cols']}")
    text = "\n".join(lines)
    if text:
        _schema_cache = (time.time(), text)
    return text


TOOL = {
    "name": "query_database",
    "description": (
        "Run ONE read-only SQL SELECT against Knightingale's Supabase database (Postgres). "
        "Returns up to 100 rows as JSON. Use it to look up carers, shifts, rosters, "
        "participants, availability, offers, progress notes, policies and anything else "
        "in the schema. Never select embedding columns. Match people by name loosely: "
        "first_name ILIKE '%isaac%' (with % on both sides), never = or ILIKE without %. "
        "If a name search finds nothing, try again more loosely (part of the name, or "
        "last_name) before saying there are no results. Dates: "
        "shifts.start_time is UTC, convert with AT TIME ZONE 'Australia/Melbourne'."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"sql": {"type": "string", "description": "A single SELECT or WITH query"}},
        "required": ["sql"],
    },
}


def call(args: dict) -> str:
    """Run the tool and return its result as a (size-capped) JSON string."""
    result = query((args or {}).get("sql", ""))
    text = json.dumps(result, default=str)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + ' ... (truncated, narrow the query)'
    return text


def schema_prompt() -> str:
    s = schema_text()
    return ("\n\nDatabase tables (read-only, via query_database):\n" + s) if s else ""


# --- carer-scoped access (carer help desk) ---------------------------------------
#
# klarra_carer_query(q, p_nurse_id) runs the SELECT as role klarra_carer_reader, which can
# read only the views in schema carer_scope (see sql/carer_scope.sql): the carer's own
# records, and everything about participants they have a shift with from 30 days ago to
# 30 days ahead, minus invoicing and funding. The database enforces this, not the prompt.

CARER_TABLE_NOTES = {
    "app_users": "this carer and their participants (app). account_type tells which",
    "app_shifts": "shifts in the app (carer, participant uuids, date). start_time/end_time are hours as numbers",
    "app_progress_notes": "progress notes in the app",
    "app_care_plans": "monthly care plans per participant",
    "app_events": "participant appointments and events",
    "app_carer_away": "this carer's holidays and sick leave",
    "app_payslips": "this carer's payslips",
    "shifts": "Klarra's shift table (nurse_id, participant_id); start_time is UTC",
    "nurses": "this carer only",
    "participants": "this carer's participants only",
    "health_profile": "participant health details (sensitive)",
    "risk_assessment": "participant risks (sensitive)",
    "helpdesk_kb": "Klarra's saved answers taught by Paul",
    "helpdesk_messages": "this carer's texts with Klarra",
    "policy_chunks": "company policy documents, chunked",
}

_carer_schema_cache: tuple[float, str] | None = None


def carer_query(sql: str, nurse_id):
    """Run one read-only query limited to this carer. Returns rows, or {'error': ...}."""
    if not nurse_id:
        return {"error": "no carer to look up data for"}
    sql = (sql or "").strip().rstrip(";").strip()
    try:
        r = db.get_client().rpc("klarra_carer_query", {"q": sql, "p_nurse_id": int(nurse_id)}).execute()
    except Exception as e:
        msg = getattr(e, "message", None) or str(e)
        logger.warning("klarra_carer_query failed: %s | %s", msg, sql)
        return {"error": msg[:500]}
    rows = r.data if isinstance(r.data, list) else (r.data or [])
    for row in rows:
        if isinstance(row, dict):
            for k in list(row):
                if k in HIDDEN_COLUMNS:
                    row.pop(k)
    return rows


def carer_schema_text(nurse_id) -> str:
    global _carer_schema_cache
    if _carer_schema_cache and time.time() - _carer_schema_cache[0] < SCHEMA_TTL:
        return _carer_schema_cache[1]
    hidden_types = ", ".join(f"'{t}'" for t in HIDDEN_TYPES)
    hidden_cols = ", ".join(f"'{c}'" for c in HIDDEN_COLUMNS)
    rows = carer_query(
        "select table_name, string_agg(column_name || ' ' || "
        "case when data_type = 'USER-DEFINED' then udt_name "
        "when data_type = 'ARRAY' then 'array' else data_type end, ', ' "
        "order by ordinal_position) as cols "
        "from information_schema.columns where table_schema = 'carer_scope' "
        f"and udt_name not in ({hidden_types}) and column_name not in ({hidden_cols}) "
        "group by table_name order by table_name",
        nurse_id,
    )
    if isinstance(rows, dict):
        return _carer_schema_cache[1] if _carer_schema_cache else ""
    lines = []
    for r in rows:
        t = r["table_name"]
        note = f"  ({CARER_TABLE_NOTES[t]})" if t in CARER_TABLE_NOTES else ""
        lines.append(f"{t}{note}: {r['cols']}")
    text = "\n".join(lines)
    if text:
        _carer_schema_cache = (time.time(), text)
    return text


CARER_TOOL = {
    "name": "query_database",
    "description": (
        "Run ONE read-only SQL SELECT. You can only see this carer's own records and the "
        "participants they have worked with in the last month or are rostered with in the "
        "next month; nothing else exists for you. Returns up to 100 rows as JSON. Use the "
        "table names exactly as listed (no schema prefix). Match names loosely with "
        "ILIKE '%name%'. Klarra's shifts.start_time is UTC, convert with "
        "AT TIME ZONE 'Australia/Melbourne'."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"sql": {"type": "string", "description": "A single SELECT or WITH query"}},
        "required": ["sql"],
    },
}


def carer_call(args: dict, nurse_id) -> str:
    result = carer_query((args or {}).get("sql", ""), nurse_id)
    text = json.dumps(result, default=str)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + ' ... (truncated, narrow the query)'
    return text


def carer_schema_prompt(nurse_id) -> str:
    s = carer_schema_text(nurse_id)
    return ("\n\nDatabase tables you can read (via query_database):\n" + s) if s else ""
