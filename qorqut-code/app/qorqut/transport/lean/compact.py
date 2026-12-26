"""Nothing empty, nothing repeated in every row, nothing only a program reads.

Only the reads named in ``READS`` are entered. A field missing from their answer says one of three things: it was empty,
its value stands in a field beside it (``REPEATS``), or only a program has a use for it (``PROGRAM_ONLY``). What all rows of
a list say alike stands once before the list, as ``same_in_all_<list>``. A field this file does not name stays, and what
somebody wrote (``WHOLE``, ``TEXT``) is never entered. Every other result, a write's or an extension's, keeps its data.
"""
import json
import re

from ..mcp_presentation import ELIDE_FALSE_KEYS

READS = frozenset({
    "actions_list", "agent_context_get", "agents_messages_list", "calendar_events_list", "context_find", "inbox_list",
    "schedules_get", "schedules_list", "sessions_get", "sessions_list", "sessions_wait", "signoffs_get", "signoffs_list",
    "tables_get", "tables_list", "tasks_get", "tasks_list", "tasks_notes_list", "tasks_overview", "tasks_thread_get",
    "timeline_get", "todo_get", "work_review_get", "workflow_runs_list"})
# No operation asks for the value shown here, and none says anything about the record.
PROGRAM_ONLY = frozenset({"engine_run_id", "input_version", "legacy_review_routing", "presentation", "recorder_kind",
                          "schema_version", "snooze_generation"})
# What a decision passes back; a card that can no longer be decided has no use for it.
DECISION_ONLY = frozenset({"payload_hash", "rejection_requires_message"})
# A field that is left out when one of these fields of the same record holds the same value.
REPEATS = {
    "author_id": ("sender_id",), "counterpart_id": ("sender_id", "recipient_id"), "created_by": ("author_id",),
    "current_recipient_id": ("recipient_id",), "current_recipient_name": ("recipient_name",),
    "current_sender_id": ("sender_id",), "current_sender_name": ("sender_name",), "decision_state": ("state",),
    "display_name": ("name",), "recorded_by": ("performed_by",), "recorder_id": ("author_id", "sender_id", "created_by"),
    "recorder_name": ("created_by_name", "sender_name"), "summary": ("text",), "updated_at": ("created_at", "recorded_at"),
    "updated_by": ("created_by",), "work_status": ("status",)}
# ``false`` in these says no more than their absence; in any other field it is an answer and stays.
FALSE_KEYS = ELIDE_FALSE_KEYS | {"children_has_more", "input_needed", "input_request_missing", "owner_note", "redacted",
                                 "truncated", "withdrawn"}
# Written by somebody, or sent back as a whole: an empty value inside is part of it.
WHOLE = frozenset({"action", "after", "arguments", "attention", "brief_page", "cells", "columns", "custom_fields",
                   "customer_profile", "decision", "draft_fields", "draft_values", "fields", "form", "input", "mail",
                   "metadata", "next_read", "output", "read_state", "result", "source", "submission", "timeline", "values"})
TEXT = frozenset({"body", "description", "excerpt", "next_step", "status_line", "summary", "text", "title", "value"})
# Read row by row: by the next call, and by the record of what an inbox read delivered.
ROW_KEYS = frozenset({"id", "source_version", "status", "unchanged_since"})
OF_ITS_ROW = ("revision", "truncated", "_cut")
TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d):(\d\d(?:\.\d+)?)(Z|[+-]\d\d:\d\d)")


def shape(call, value):
    # The size cut of an inbox page still asks which detail it holds.
    if value.get("response_detail") == "compact" and call.operation != "inbox_list":
        value = {key: item for key, item in value.items() if key != "response_detail"}
    data = value.get("data")
    if call.operation not in READS or not isinstance(data, dict):
        return value
    data = _record(data, answer=True)
    if data.get("timeline_omitted"):
        data["timeline_omitted"] = True     # the call asked for that itself
    return {**value, "data": data}


def _record(record, answer=False):
    """``record`` without what says nothing. An empty list of the ``answer`` itself stays: it says that there is none."""
    kept = {}
    settled = record.get("actionable") is False
    for key, value in record.items():
        if key in PROGRAM_ONLY or (settled and key in DECISION_ONLY) or _repeats(record, key, value):
            continue
        if key == "attribution" and isinstance(value, dict):
            value = _attribution(value, record)
        elif key not in WHOLE:
            value = _value(key, value)
        if value is None or value == "" or value == {} or (value == [] and not answer) or (value is False and key in FALSE_KEYS):
            continue
        if isinstance(value, list) and key not in WHOLE:
            shared, value = _shared(key, value)
            if shared:
                kept[f"same_in_all_{key}"] = shared
        kept[key] = value
    return kept


def _value(key, value):
    if isinstance(value, dict):
        return _record(value)
    if isinstance(value, list):
        return [_record(item) if isinstance(item, dict) else item for item in value]
    if isinstance(value, str) and 20 <= len(value) <= 32 and key not in TEXT and "cursor" not in key:
        return _minute(key, value)
    return value


def _minute(key, value):
    """A time to the minute. Seconds go from the time something happened (``..._at``) or was last seen; any other time, which
    may bound the next read, only loses seconds that are zero."""
    time = TIME.fullmatch(value)
    if not time or not (key.endswith("_at") or key == "unchanged_since" or float(time[2]) == 0):
        return value
    return time[1] + ("Z" if time[3] == "+00:00" else time[3])


def _repeats(record, key, value):
    for other in REPEATS.get(key, ()):
        beside = record.get(other)
        if value == beside or (key == "display_name" and isinstance(value, str) and isinstance(beside, str)
                               and value.casefold() == beside.casefold()):
            return True
    return False


def _attribution(value, record):
    """Who a text comes from, where it is not simply its author's; the quoted words only where they are not the text itself."""
    return {key: item for key, item in value.items()
            if not (key == "kind" and item == "self") and not (key == "statement_text" and item == record.get("body"))}


def _shared(name, rows):
    """What all rows say alike, and the rows without it, where that is shorter."""
    if len(rows) < 3 or not all(isinstance(row, dict) for row in rows):
        return None, rows
    first, *others = rows
    shared = {key: value for key, value in first.items()
              if key not in ROW_KEYS and key not in WHOLE and key not in TEXT and not key.endswith(OF_ITS_ROW)
              and all(key in row and row[key] == value for row in others)}
    said = len(json.dumps(shared, ensure_ascii=False, separators=(",", ":"))) - 1
    if (said * len(others) <= len(f'"same_in_all_{name}":{{}}')) or any(len(row) == len(shared) for row in rows):
        return None, rows
    return shared, [{key: value for key, value in row.items() if key not in shared} for row in rows]
