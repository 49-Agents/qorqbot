"""A write answers with a receipt: ids, revision, state, what the service chose or changed, and whatever went wrong.

The caller has just written the record, so its texts, lists and names are not sent back. ``RECEIPTS`` names, per operation,
the records in ``data`` that repeat it and what stays of each: a field stands beside the argument that sets it and stays only
when the stored value is not the one that was sent; a field without an argument always stays. Everything else in ``data``
stays as it is, warnings and hints included, and an operation that is not named here passes unchanged. That is how the tools
of extensions, and the results that programs read from the transcript, keep their form.
"""
from __future__ import annotations

from datetime import datetime

from ..mcp_presentation import TASK_WRITE_FIELDS, TASK_WRITES, select

# Stays in every record.
NEWS = ("warning", "warnings", "error", "errors", "receipt_id")
ALWAYS = None
SCHEDULE = {"schedule": {"id": ALWAYS, "name": ALWAYS, "status": ALWAYS, "revision": ALWAYS, "next_at": ALWAYS,
                         "paused_reason": ALWAYS, "approval": ALWAYS, "reminder": {
                             "state": ALWAYS, "occurrence_id": ALWAYS, "due_at": "until", "notification_delivery": ALWAYS}}}
TIMELINE = {"item": {"type": "item.type", "id": "item.id"}}
RECEIPTS = {
    "signoffs_input_create": {
        "signoff": {"id": ALWAYS, "state": ALWAYS, "title": "form.title", "review_scope": ALWAYS, "report_task": "report_task"},
        "link": {"id": ALWAYS, "revision": ALWAYS, "source": "source"},
        "tab": {"title": ALWAYS, "url": ALWAYS}},
    "signoffs_source_link": {"link": {"id": ALWAYS, "revision": ALWAYS, "signoff_id": "signoff_id", "source": "source"}},
    "signoffs_attention_set": {"signoff": {
        "id": ALWAYS, "state": ALWAYS, "decision_state": ALWAYS, "execution_state": ALWAYS, "proposal_revision": ALWAYS,
        "status_revision": ALWAYS, "superseded_by_id": ALWAYS, "attention": {
            "notify": "attention.notify", "urgent": "attention.urgent", "blocking": "attention.blocking",
            "reason": "attention.reason", "deadline": "attention.deadline", "snoozed_until": ALWAYS, "next_notify_at": ALWAYS}}},
    "sessions_start": {"session": {
        "id": ALWAYS, "state": ALWAYS, "reason": ALWAYS, "end_reason": ALWAYS, "folder": ALWAYS, "title": "title",
        "task_ids": "task_ids", "type": "type", "client": "client", "model": "model"}},
    "actions_record": {"action": {
        "action_id": ALWAYS, "revision": ALWAYS, "text": "text", "category": "category", "occurred": {"instant": ALWAYS},
        "projects": "project_ids", "performed_by": "performed_by", "tags": "tags", "related_objects": "related_objects"}},
    "tables_rows_write": {"rows": {"id": ALWAYS, "revision": ALWAYS},
                          "table": {"id": ALWAYS, "revision": ALWAYS, "archived": ALWAYS}},
    "tables_create": {"table": {
        "id": ALWAYS, "revision": ALWAYS, "project_id": "project_id", "title": "title", "description": "description",
        "columns": "columns", "table_kind": "table_kind", "crm_config": "crm_config", "versioning": ALWAYS}},
    "schedules_message_dismiss": SCHEDULE, "schedules_message_snooze": SCHEDULE, "schedules_pause": SCHEDULE,
    "schedules_remove": SCHEDULE, "schedules_tasks_set": {"schedule": {**SCHEDULE["schedule"], "tasks": ALWAYS}},
    "timeline_file": TIMELINE, "timeline_file_answer": TIMELINE,
}
# Beside those records: the clock of the call, and what the tool's own description already says.
LEFT_OUT = {"actions_record": ("now", "timezone"), "files_link": ("target", "note"), "inbox_resolve": ("schema_version",),
            "timeline_file": ("next_read",), "timeline_file_answer": ("next_read",)}
OUTCOME = {"id": ALWAYS, "revision": ALWAYS, "state": ALWAYS, "evidence_id": ALWAYS}
# An outcome that is still open also says who acts next, when, and what is in the way.
OPEN_OUTCOME = {**OUTCOME, "next_actor_id": "next_actor_id", "next_actor_name": ALWAYS, "next_check_at": "next_check_at",
                "blocker": "blocker", "due": ALWAYS}
OPEN_STATES = ("open", "blocked")


def shape(call, value):
    data, records, left_out = value.get("data"), RECEIPTS.get(call.operation, {}), LEFT_OUT.get(call.operation, ())
    if not isinstance(data, dict):
        return value
    if call.operation in TASK_WRITES and isinstance(data.get("task"), dict):
        return {**value, "data": {**data, "task": _task(data["task"], call.arguments)}}
    if not records and not left_out:
        return value
    data = {key: _record(item, records[key], call.arguments) if key in records else item
            for key, item in data.items() if key not in left_out}
    return {**value, "data": {key: item for key, item in data.items() if key not in records or item}}


def _record(record, fields, arguments):
    """``record`` (or each record of a list) with the fields that stay."""
    if isinstance(record, list):
        return [_record(item, fields, arguments) for item in record]
    if not isinstance(record, dict):
        return record
    kept = select(record, NEWS)
    for field, rule in fields.items():
        if field not in record:
            continue
        value, given = record[field], None
        if isinstance(rule, dict):
            value = _record(value, rule, arguments)
        elif rule is not ALWAYS:
            given = _argument(arguments, rule)
            if _was_sent(value, given):
                continue
        if given or value not in (None, {}, []):
            kept[field] = value
    return kept


def _task(task, arguments):
    """A Task write's receipt (``mcp_presentation.task_receipt``) without what the call itself set."""
    sent = arguments["changes"] if isinstance(arguments.get("changes"), dict) else arguments
    kept = {key: value for key, value in task.items() if key not in ("input_version", "next_read")}
    for argument, field in (*TASK_WRITE_FIELDS, ("project_id", "project_id"), ("result", "status_line")):
        # The state is always said. The trace finds a Task's new title in the receipt.
        if field not in kept or argument not in sent or field == "status" or (field == "title" and sent is not arguments):
            continue
        if _was_sent(kept[field], sent[argument]):
            del kept[field]
        elif field == "fields" and isinstance(kept[field], dict) and isinstance(sent[argument], dict):
            kept[field] = {key: value for key, value in kept[field].items() if not _was_sent(value, sent[argument].get(key))}
    if kept.get("work_status") == kept.get("status"):
        kept.pop("work_status", None)
    for field, names in (("note", ("id",)), ("assignees", ("id", "name")), ("workers", ("id", "name", "ended")),
                         ("input_requests", ("id", "title"))):
        if field in kept:
            kept[field] = _record(kept[field], dict.fromkeys(names, ALWAYS), arguments)
    # The reported outcome stands first in a receipt; one that could not be recognized is the whole Task, with the outcomes' dates.
    if (isinstance(kept.get("outcomes"), list) and kept["outcomes"]
            and not any("created_at" in row for row in kept["outcomes"])):
        reported, *others = kept["outcomes"]
        left = [row for row in others if row["state"] in OPEN_STATES]
        kept["outcomes"] = [_record(reported, OPEN_OUTCOME if reported["state"] in OPEN_STATES else OUTCOME, arguments), *left]
        kept["outcomes_settled"] = len(others) - len(left) + (reported["state"] not in OPEN_STATES)
    return kept


def _argument(arguments, path):
    for name in path.split("."):
        arguments = arguments.get(name) if isinstance(arguments, dict) else None
    return arguments


def _was_sent(value, given):
    """Whether ``value`` is the argument ``given`` as it was sent: the same value or time, the record it names, or the size a
    receipt shows in place of a long text."""
    if value == given:
        return True
    if isinstance(value, str) and isinstance(given, str):
        return _instant(value) is not None and _instant(value) == _instant(given)
    if isinstance(value, dict):
        if value.keys() == {"characters", "read"}:
            return isinstance(given, str) and value["characters"] == len(given)
        if not isinstance(given, dict):
            return value.get("id") is not None and value["id"] == given
        # A record that was only named: what else is shown of it is its own, not what this write filled in.
        named = given.keys() & {"id", "type", "project_id"} if "id" in given and given.keys() <= {"id", "type", "project_id"} else value
        return all(key in given and _was_sent(value.get(key), given[key]) for key in named)
    if isinstance(value, list) and isinstance(given, list):
        return len(value) == len(given) and all(any(_was_sent(item, other) for other in given) for item in value)
    return False


def _instant(text):
    try:
        found = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return found if found.tzinfo else None
