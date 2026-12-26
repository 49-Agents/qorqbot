"""MCP-only indexes and receipts; canonical domain results remain authoritative.

Projection happens after execution, including idempotent replay. Detail selection
must never enter a prepared mutation or replace an evidence read.
"""

from qorqut_agentic.behavior.tool_help import text as instruction_text

from collections import Counter
import copy
import hashlib
import json
import re

import yaml

from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut.signoffs.execution import shown_state
from qorqut_operations.contracts import DomainError


TASK_WRITES = frozenset({"tasks_create", "tasks_update", "tasks_assign", "tasks_complete", "tasks_comment",
                         "tasks_outcome_report"})
SUBMISSION_WRITES = frozenset({
    "signoffs_submission_claim", "signoffs_submission_resolve", "signoffs_submission_handle",
    "signoffs_submission_block", "signoffs_submission_track"})
SIGNOFF_COMPLETION_WRITES = frozenset({
    "signoffs_reject", "signoffs_input_cancel", "signoffs_input_answer_delegated"})
RECEIPT_WRITES = frozenset({"agents_message_send", "signoffs_input_create", "inbox_resolve"})
INDEX_READS = frozenset({"signoffs_list", "signoffs_get", "inbox_list", "agents_activity_list",
    "agents_messages_list", "agents_message_recipients", "tables_rows_list",
    "tasks_get", "tasks_notes_list", "tasks_thread_get", "operations_describe",
    "schedules_list", "schedules_get", "sessions_list", "sessions_get"})
# Already-lean reads gain default elision and the full-detail escape hatch only.
ELIDE_ONLY_READS = frozenset({"tasks_overview", "assignees_list", "tables_list"})
# Reads and two writes whose whole answer is too much for the next step: the account's capability view, the conversation's
# followed-by and a timeline filing's state are each read in full through response_detail=full (and by their own reads).
CONCISE_RESULT_OPERATIONS = frozenset({"fastmail_capabilities_get", "conversation_history_search", "timeline_file",
                                       "timeline_file_answer"})
COMPACT_OPERATIONS = (TASK_WRITES | SUBMISSION_WRITES | RECEIPT_WRITES | INDEX_READS | SIGNOFF_COMPLETION_WRITES
    | ELIDE_ONLY_READS | CONCISE_RESULT_OPERATIONS | {"tasks_list", "work_review_get", "tables_rows_write", "agent_config_get"})
SUMMARY_OPERATIONS = frozenset({"agents_activity_list"})
DETAIL_SCHEMA = {"enum": ["compact", "full", "text"], "default": "compact",
    "description": instruction_text('mcp-presentation-compact-receipt-index-by-default-platform-defaults')}
SUMMARY_DETAIL_SCHEMA = {"enum": ["compact", "summary", "full", "text"], "default": "compact",
    "description": instruction_text('mcp-presentation-compact-by-default-summary-is-a-bounded')}
# false means "default/absent" for these flags; other false values (available,
# actionable, ready, all_ok, sending_configured, ...) are meaningful answers.
ELIDE_FALSE_KEYS = frozenset({"closed", "paused", "archived", "snoozed", "has_more",
    "metadata_stale", "blocked", "stale",
    "inbox_owner", "work_stale", "is_owner", "title_truncated"})
# Table cell values are data, and attention flags are read-before-write state
# that agents send back complete; neither is a presentation default. A null
# project_id inside source means "Global object" and is not a default either.
ELIDE_PRESERVED_KEYS = frozenset({
    # These are authored or arbitrary user-data sections. Their empty, false,
    # zero and null values are meaningful and must not be treated as platform
    # defaults by recursive presentation elision.
    "attention", "attribution", "body", "cells", "content", "custom_fields", "data_json",
    "deferred_until",
    "metadata", "notes", "output", "payload", "reason", "references", "requested_response", "source",
    "summary", "values",
})
CONFIG_DETAIL_SCHEMA = {"enum": ["compact", "summary", "context", "full"], "default": "compact",
    "description": instruction_text('mcp-presentation-identity-scope-by-default-summary-is-readiness')}
TOOL_NAMES_SCHEMA = {"type": "array", "minItems": 1, "maxItems": 20, "uniqueItems": True,
    "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 100},
    "description": instruction_text('mcp-presentation-optional-exact-operation-names-aliases-whose-current')}
SECTIONS_SCHEMA = {"type": "array", "minItems": 1, "maxItems": 20, "uniqueItems": True,
    "items": {"type": "string", "minLength": 1, "maxLength": 120},
    "description": instruction_text('mcp-presentation-context-only-return-exactly-these-sections-of')}
# A Task write's receipt: identity and state to carry into the next call, the values this
# call set as they were stored, and what the write itself reported (a note, closed children).
# Notes and children stay behind detail="full".
TASK_RECEIPT_STATE = ("due", "snoozed_until", "snoozed", "unresolved_blockers", "input_requests",
    "input_needed", "input_request_missing", "archived")
# A write's argument spelling beside the record key that shows the same value as stored: the
# domain normalizes (snooze time, labels, holder and parent names), so the receipt is its answer.
TASK_WRITE_FIELDS = (("title", "title"), ("task_type", "task_type"), ("record_type", "record_type"),
    ("kind", "kind"), ("status", "status"), ("due", "due"), ("snoozed_until", "snoozed_until"),
    ("next_step", "next_step"), ("overview", "overview"), ("status_line", "status_line"), ("tags", "tags"),
    ("fields", "fields"), ("archived", "archived"), ("customer_kind", "customer_kind"),
    ("customer_state", "customer_state"), ("customer_profile", "customer_profile"),
    ("email_conversation_id", "email_conversation_id"), ("parent_id", "parent"),
    ("assignee_ids", "assignees"), ("worker_ids", "workers"), ("blocked_by", "blockers"))
# A write that carries its own discussion entry says so by naming one of these.
TASK_NOTE_ARGUMENTS = ("note", "text", "result", "relay", "summary")
TASK_RECEIPT_CHILD_LIMIT = 10
# Prose longer than this is the caller's own text: the receipt confirms it by size, not by repeating it.
TASK_RECEIPT_TEXT_LIMIT = 200
# A created Signoff's receipt: what it is and where it is reviewed. No later agent call passes its revisions or hash
# back (cancel, comment and attention take the id alone), so the receipt carries neither them nor the stored alert.
SIGNOFF_FIELDS = ("id", "title", "state", "review_scope", "report_task")
MESSAGE_RECEIPT_FIELDS = ("id", "event_id", "thread_id", "created_at", "recipient_id", "recipient_name")
# Index rows keep identities/revisions the agent passes back and the human-readable
# columns; duplicated identity spellings, per-row attribution and echoed parent IDs
# are read through the full-detail escape hatch or the record's own read tool.
SIGNOFF_INDEX_FIELDS = ("id", "review_scope", "proposal_revision", "status_revision", "state",
    "decision_state", "actionable", "execution_state", "held_until", "category", "input_kind", "operation_name", "title", "report_task",
    "proposer_agent_id", "proposer_display_name", "initiated_by_display_name",
    "attention", "job_id", "outcome", "created_at", "updated_at", "supersedes_id", "superseded_by_id")
# A Signoff read answers the decision it records: the bindings a later call passes back, the owner's answer whole, and
# the question it answers. The proposal preview and the submitted form are bounded indexes that name the full read.
SIGNOFF_ATTENTION_FLAGS = ("notify", "urgent", "blocking")
# The attention settings signoffs_attention_set sends back, besides the flags: why, by when, and an owner snooze.
SIGNOFF_ATTENTION_TERMS = ("reason", "deadline", "snoozed_until")
SIGNOFF_CHANGES = 5
SIGNOFF_CHANGE_FIELDS = 8
SIGNOFF_FIELD_VALUE = 300
SIGNOFF_EXPLANATION = 1500
SIGNOFF_CHOICES = ("id", "label")
SIGNOFF_PREVIEW_MORE = 'response_detail=full for the whole preview'
SIGNOFF_FORM_MORE = 'response_detail=full for the submitted form'
SIGNOFF_HISTORY_MORE = 'response_detail=full for the saved versions'
INBOX_EVENT_FIELDS = ("id", "source_type", "source_id", "event_type", "summary", "created_at",
    "project_id", "actor_name", "message", "source", "entries", "entries_more",
    "submission_id", "submission_status", "has_owner_note", "outcome_decision", "linked_tasks",
    "kind", "status", "source_version", "schema_version", "owner_note", "wake", "unattended_tasks", "unattended_tasks_more")
# The longest ask text of a compact one-event detail.
INBOX_ASK_TEXT = 200
# A pending event keeps the id it is acknowledged by, what it is about, who acted, one timestamp and the summary; the
# project has one spelling, the id the follow-up calls take back. Its thread entries are history: the latest few, each
# bounded, the count of the rest, and the source read that returns them whole.
INBOX_ENTRY_LIMIT, INBOX_ENTRY_TEXT = 3, 300
ENTRY_READS = {"tasks": "tasks_get", "signoffs": "signoffs_notes_list"}
# A message keeps the owner's own body whole (an authenticated instruction is never shortened) and bounds any other
# body, and the recipient's acknowledgement outcome, to its head; the cut names the full length and the read for it.
MESSAGE_TEXT_LIMIT = 300
# A reminder event's compact pointer: the identities the reminder operations take back, the due time, the explicit urgency and
# the recipient-authorized link. The text is already the event summary.
REMINDER_POINTER_FIELDS = ("reminder_id", "occurrence_id", "due_at", "time_critical", "project_id")
REMINDER_LINK_FIELDS = ("type", "id", "project_id")
REMINDER_VALUE_LIMIT = 200
MESSAGE_ITEM_FIELDS = ("id", "event_id", "thread_id", "reply_to", "sender_id", "sender_name",
    "recipient_id", "recipient_name", "current_sender_id", "current_sender_name", "current_recipient_id",
    "current_recipient_name", "counterpart_id", "body", "summary", "created_at", "acknowledged_at", "outcome",
    "author_id", "recorder_id", "recorder_name", "attribution", "is_owner")
ACTIVITY_AGENT_FIELDS = ("agent_id", "name", "role_id", "project_id", "project_slug",
    "state", "last_seen_at", "sessions", "inbox")
ACTIVITY_SESSION_FIELDS = ("session_id", "runtime", "state", "last_seen_at", "work_revision",
    "items", "item_keys", "items_complete", "items_replacement_safe", "checkpoint", "inbox_owner", "work_stale")
RECIPIENT_FIELDS = ("agent_id", "name", "role_id", "project_id", "project_slug", "group")
TABLE_ROW_FIELDS = ("id", "position", "revision", "cells")
# A table read of more rows than this is looked through: its long cells show their start.
TABLE_WHOLE_ROWS, TABLE_CELL_TEXT = 10, 120
TABLE_INDEX_FIELDS = ("id", "project_id", "title", "description", "table_kind", "revision", "row_count", "archived", "updated_at")
# How much of a long text a list row shows.
ROW_TEXT = 200
SCHEDULE_ROW_FIELDS = ("id", "revision", "name", "kind", "when", "status", "paused_reason", "next_at", "project_id")
SCHEDULE_ROUTINE_FIELDS = ("program", "why", "available", "unavailable_reason")
SCHEDULE_REMINDER_FIELDS = ("recipient_id", "state", "occurrence_id", "time_critical", "notification_delivery")
TASK_NOTE_FIELDS = ("id", "body", "created_by_name", "author_id", "recorder_id", "recorder_name", "created_at")
# A capability view names the account, what it advertises and the two lists the mail operations take ids from: each folder by
# its id, name and role (counts the engine already reports, and only those), each sending identity by its id, address and name.
# Folder rights, parents and ordering and an identity's reply-to and bcc are read through the folder and identity lists.
FASTMAIL_FOLDER_FIELDS = ("id", "name", "role")
FASTMAIL_FOLDER_COUNTS = ("totalEmails", "unreadEmails", "totalThreads", "unreadThreads")
FASTMAIL_IDENTITY_FIELDS = ("id", "email", "name")
# An agent that ran many sessions costs the most: its newest ones are where its current work is, and the rest are counted.
ACTIVITY_SESSIONS = 3
# A Task read is the decision view: identity/revision, state, holders, blocked/due/snooze, the pending owner input, the
# parent and the bounded children. Agent reads carry a conversation pointer and omit settled outcomes by default,
# including in full detail.
TASK_DECISION_FIELDS = ("id", "project_id", "project_name", "revision", "title", "status", "work_status", "kind",
    "created_by", "created_by_name",
    "input_needed", "input_requests", "input_version", "input_request_missing", "due", "snoozed", "snoozed_until",
    "assignee_ids", "assignees", "worker_ids", "workers", "blocked_by", "blockers", "unresolved_blockers",
    "parent_id", "parent", "status_line", "next_step", "note_count")
# An index row is what picking the next Task needs: identity/revision, state, holders, blocked state, due/snooze, project
# and a bounded next step. Read the full Task with tasks_get and the conversation with tasks_notes_list.
TASK_INDEX_FIELDS = ("id", "project_id", "project_name", "revision", "title", "status", "work_status", "kind",
    "assignees", "workers", "blocked_by", "unresolved_blockers", "due", "snoozed", "snoozed_until", "next_step",
    "match", "more_entries")
TASK_PERSON_FIELDS = ("id", "kind", "name", "display_name", "ended")
# What the caller of an outcome report just sent, and what the outcome already said before it.
TASK_REPORT_KNOWN = frozenset({"task_id", "description", "source_ref", "evidence_key", "evidence_requirement", "next_actor_name",
    "created_at", "created_by", "updated_at", "evidence_recorded_by", "last_event_id"})
TASK_OUTCOME_FIELDS = ("id", "revision", "description", "evidence_key", "evidence_requirement", "next_actor_id", "next_actor_name", "next_check_at",
    "state", "blocker")
TASK_NEXT_STEP_LIMIT = 120
TASK_CHILD_PREVIEW = 5
TASK_NOTE_PREVIEW = 3
# A handover note that goes on from the one before it says so where its text starts, on any of its lines.
HANDOVER_GOES_ON = re.compile(r"^Handoff: (?:[^\n]*? is \w+\. )?(?:unchanged|same as|no change)\b", re.I | re.M)
# Notes written by a person, or an agent relaying the owner's own words (discussion.threads.OWNER_RELAYS), are kept whole.
OWNER_NOTE_KINDS = frozenset({"explicit_owner_statement", "owner_intent"})
HOLDER_TASK_PREVIEW = 5
WORK_REVIEW_PREVIEW = 3
FOLLOWED_OUTCOMES = 3


def select(value, keys):
    return {key: value[key] for key in keys if key in value}


def cut_text(value, key, limit):
    """Bound one long text to its head; the cut names its full length and the read that returns it whole."""
    text = value.get(key)
    if not isinstance(text, str) or len(text) <= limit:
        return value
    value[key] = text[:limit]
    value[f"{key}_cut"] = {"characters": len(text), "read": "response_detail=full"}
    return value


def inbox_entry(entry):
    """One thread entry, its text bounded; the documented truncated marker says the rest is at the source."""
    if not isinstance(entry, dict):
        return entry
    entry = dict(entry)
    text = entry.get("text")
    if isinstance(text, str) and len(text) > INBOX_ENTRY_TEXT:
        entry["text"] = text[:INBOX_ENTRY_TEXT]
        entry["truncated"] = True
    return entry


def inbox_mail(item):
    """Only the authorized new-mail pointer's counts and already bounded headers, never message bodies."""
    mail = item.get("mail")
    if (item.get("source_type") != "mail_arrivals" or item.get("event_type") != "new_mail"
            or not isinstance(mail, dict) or not isinstance(mail.get("mailboxes"), list)):
        return {}
    boxes = []
    for box in mail["mailboxes"]:
        if not isinstance(box, dict) or not isinstance(box.get("messages"), list):
            continue
        messages = [select(message, ("sender", "subject")) for message in box["messages"] if isinstance(message, dict)]
        boxes.append({**select(box, ("address", "count")), "messages": messages})
    index = {**select(mail, ("count",)), "mailboxes": boxes}
    _count_inbox_headers(index)
    return {"mail": index}


def _count_inbox_headers(mail):
    """Both compaction and the wire size cap can remove headers; count only what is actually shown."""
    mail["shown"] = sum(len(box["messages"]) for box in mail["mailboxes"])
    if isinstance(mail.get("count"), int):
        mail["more"] = max(0, mail["count"] - mail["shown"])


def inbox_entries(value):
    """A pending event's latest thread entries, each bounded, and the count and read of the rest."""
    entries = value.get("entries")
    if not isinstance(entries, list):
        return {}
    latest = [inbox_entry(entry) for entry in entries[-INBOX_ENTRY_LIMIT:]]
    further = len(entries) + (value.get("entries_more") if isinstance(value.get("entries_more"), int) else 0) - len(latest)
    result = {"entries": latest}
    if further:
        result["entries_more"] = further
        if value.get("source_type") in ENTRY_READS:
            result["entries_read"] = ENTRY_READS[value["source_type"]]
    return result


def bounded_text(value, limit):
    """``(text, cut)``: ``value`` cut to at most ``limit`` characters with a visible mark when it had to be shortened."""
    if not isinstance(value, str) or len(value) <= limit:
        return value, False
    return value[:limit - 1] + "…", True


def task_note(value):
    """One Task note without a second spelling of the same author.

    The recorder is kept only when it differs from the author (an owner relay recorded by an agent); a note the author
    recorded has one identity, so its recorder fields would repeat the author's. The attribution leaves out what the note
    itself says, and is gone when that is all of it: the author wrote it. ``audience`` is there when it is not ``working``.
    """
    note = select(value, TASK_NOTE_FIELDS)
    if (note.get("recorder_id") == note.get("author_id")
            and note.get("recorder_name") == note.get("created_by_name")):
        note.pop("recorder_id", None)
        note.pop("recorder_name", None)
    attribution = value.get("attribution")
    if isinstance(attribution, dict):
        said = {"owner_id": value.get("author_id"), "statement_text": value.get("body"), "audience": value.get("audience")}
        attribution = {key: item for key, item in attribution.items() if key not in said or item != said[key]}
    if attribution and attribution != {"kind": "self"}:
        note["attribution"] = attribution
    if value.get("refs"):
        note["refs"] = value["refs"]
    if value.get("audience") not in (None, "working"):
        note["audience"] = value["audience"]
    return note


def thread_entry(value):
    """One entry of a Task's thread: a note, or what the system recorded, with the change it recorded."""
    entry = task_note(value)
    if value.get("kind") == "system":
        entry.update(select(value, ("kind", "change")))
    if value.get("summary"):
        entry["summary"] = value["summary"]
    return entry


def current_notes(notes, handovers):
    """``(notes, count)``: the notes without older handover notes, and how many those are. ``handovers`` are the ids of the
    handover notes. Of each author the newest stays, and the newest before it that says more than that the work goes on: a
    detail is often only in that one."""
    written = {}
    for note in sorted((note for note in notes if isinstance(note, dict) and note.get("id") in handovers),
                       key=lambda note: (note["created_at"], note["id"]), reverse=True):
        written.setdefault(note["author_id"], []).append(note)
    older = set()
    for _newest, *rest in written.values():
        before = next((note for note in rest if not HANDOVER_GOES_ON.search(note["body"])), None)
        older.update(note["id"] for note in rest if note is not before)
    return [note for note in notes if not (isinstance(note, dict) and note.get("id") in older)], len(older)


def owner_note(value):
    """Whether a Task note holds a person's words: written by a human, by the installation owner, or relayed from them."""
    attribution = value.get("attribution")
    return (value.get("author_kind") == "human" or value.get("is_owner") is True
            or (isinstance(attribution, dict) and attribution.get("kind") in OWNER_NOTE_KINDS))


def _task_notes(task, handovers):
    """The newest notes, each author's current handover notes and every other returned note that holds the owner's words,
    verbatim; the rest is counted. A Task read returns its notes newest first."""
    notes = task.get("notes")
    if not isinstance(notes, list):
        return {}
    current, older = current_notes(notes, handovers)
    shown = [note for index, note in enumerate(current)
             if index < TASK_NOTE_PREVIEW or (isinstance(note, dict) and (note.get("id") in handovers or owner_note(note)))]
    result = {"notes": [task_note(note) if isinstance(note, dict) else note for note in shown]}
    if older:
        result["older_handover_notes"] = older
    if len(shown) < len(current):
        result["notes_omitted"] = len(current) - len(shown)
    if len(shown) < len(notes):
        result["notes_omitted_read"] = "response_detail=full returns them; tasks_notes_list pages older notes"
    return result


def _task_children(task):
    """The first children with a count; the rest is one tasks_list call."""
    children = task.get("children")
    if not isinstance(children, list) or not children:
        return {}
    result = {"children": children[:TASK_CHILD_PREVIEW], "children_count": len(children)}
    if task.get("children_has_more"):
        result["children_has_more"] = True
    if len(children) > TASK_CHILD_PREVIEW:
        result["children_omitted"] = len(children) - TASK_CHILD_PREVIEW
    if len(result) > 2:
        result["children_read"] = "tasks_list(parent_id=<this Task's id>, include_closed=true) lists every child"
    return result


def _task_outcomes(task, *, include_settled=False):
    """The requested outcomes, with what proves them and who acts next."""
    outstanding = [select(row, TASK_OUTCOME_FIELDS) for row in task.get("outcomes") or ()
                   if isinstance(row, dict) and (include_settled or row.get("state") in ("open", "blocked"))]
    return {"outcomes": outstanding} if outstanding else {}


def _task_person(value):
    person = select(value, TASK_PERSON_FIELDS)
    if str(person.get("name")).casefold() == str(person.get("display_name")).casefold():
        person.pop("name", None)
    return person


def _said_once(task):
    """Drop what another field of the same Task says. People are named once, in ``workers`` or ``assignees``; elsewhere
    their id stands for them."""
    def listed(key):
        return {row.get("id") for row in task.get(key) or () if isinstance(row, dict)}
    if task.get("assignee_ids") and set(task["assignee_ids"]) <= listed("workers"):
        task.pop("assignees", None)
    for ids, rows in (("assignee_ids", "assignees"), ("worker_ids", "workers"), ("blocked_by", "blockers")):
        if set(task.get(ids) or ()) <= listed(rows):
            task.pop(ids, None)
    if task.get("work_status") == task.get("status"):
        task.pop("work_status", None)
    if task.get("parent"):
        task.pop("parent_id", None)
    named = listed("workers") | listed("assignees")
    if task.get("created_by") in named:
        task.pop("created_by_name", None)
    for outcome in task.get("outcomes") or ():
        if outcome.get("next_actor_id") in named:
            outcome.pop("next_actor_name", None)
    return task


def task_decision(value, arguments, handovers=()):
    """The decision view of one Task; full detail includes the other fields requested by the caller."""
    result = select(value, TASK_DECISION_FIELDS)
    for key in ("assignees", "workers"):
        if isinstance(result.get(key), list):
            result[key] = [_task_person(person) if isinstance(person, dict) else person for person in result[key]]
    result.update(_task_children(value))
    result.update(_task_outcomes(value, include_settled=arguments.get("include_settled_outcomes") is True))
    if value.get("outcomes_settled"):
        result["outcomes_settled"] = value["outcomes_settled"]["count"]
    result.update(_task_notes(value, handovers))
    # ``associated`` is there only when the call asked for it, and a cursor only when it pages through the notes here.
    for key in (("notes_next_cursor",) if arguments.get("notes_cursor") else ()) + ("notes_hidden", "associated"):
        if value.get(key) is not None:
            result[key] = value[key]
    return _said_once(result)


def task_index(value):
    """One index row for a Task list: state, holders, blocked state, due/snooze and a bounded next step."""
    result = select(value, TASK_INDEX_FIELDS)
    for key in ("assignees", "workers"):
        if isinstance(result.get(key), list):
            result[key] = [select(person, TASK_PERSON_FIELDS) if isinstance(person, dict) else person
                           for person in result[key]]
    if "next_step" in result:
        result["next_step"], cut = bounded_text(result["next_step"], TASK_NEXT_STEP_LIMIT)
        if cut:
            result["next_step_truncated"] = True
    return result


def bounded_holders(data):
    """Each holder's first Tasks, with the count of the rest of the page; full detail keeps the whole page."""
    bounded, holders = 0, []
    for group in data.get("holders", []):
        tasks = group.get("tasks") if isinstance(group, dict) else None
        if isinstance(tasks, list) and len(tasks) > HOLDER_TASK_PREVIEW:
            group = {**group, "tasks": tasks[:HOLDER_TASK_PREVIEW],
                     "tasks_not_shown": len(tasks) - HOLDER_TASK_PREVIEW}
            bounded += group["tasks_not_shown"]
        holders.append(group)
    result = {**data, "holders": holders}
    if bounded:
        result["holders_bounded"] = {
            "tasks_per_holder": HOLDER_TASK_PREVIEW, "tasks_not_shown": bounded,
            "read": 'response_detail="full" shows the rest of this page; next_cursor continues to the next page'}
    return result


def _bounded_review_section(section):
    """One work-review list cut to its newest rows, and how many rows the compact view left out."""
    result = dict(section)
    omitted = 0
    items = section.get("items")
    if isinstance(items, list) and len(items) > WORK_REVIEW_PREVIEW:
        omitted = len(items) - WORK_REVIEW_PREVIEW
        result["items"] = items[-WORK_REVIEW_PREVIEW:]
        result["items_omitted"] = omitted
    for key, value in section.items():
        if isinstance(value, dict):
            result[key], nested = _bounded_review_section(value)
            omitted += nested
    return result, omitted


def bounded_review(data):
    """Every work-review list keeps its newest rows and its counts; full detail returns the read's whole page. What was carried
    out stays whole: the review is read to find one person or send in it."""
    whole = {key: data[key] for key in ("carried_out",) if key in data}
    result, omitted = _bounded_review_section({key: value for key, value in data.items() if key not in whole})
    result = {key: whole.get(key, result.get(key)) for key in data}
    if omitted:
        result["items_bounded"] = {
            "items_per_list": WORK_REVIEW_PREVIEW, "items_omitted": omitted,
            "read": 'response_detail="full" returns every item this read returned; a larger limit reads older ones'}
    return result


def message_item(value):
    """Compact message; current participants appear only when they differ from the originals.

    The owner's own body stays whole. Any other body, and the acknowledgement outcome, keeps its head, and the cut
    names the whole length and the read that returns it."""
    item = select(value, MESSAGE_ITEM_FIELDS)
    for side in ("sender", "recipient"):
        if item.get(f"current_{side}_id") == item.get(f"{side}_id"):
            item.pop(f"current_{side}_id", None)
            item.pop(f"current_{side}_name", None)
    if not value.get("is_owner"):
        cut_text(item, "body", MESSAGE_TEXT_LIMIT)
    cut_text(item, "outcome", MESSAGE_TEXT_LIMIT)
    return item


def reminder_item(value):
    """Bounded reminder pointer of an inbox event; nothing the service did not already authorize for the recipient."""
    def bounded(fields, source):
        return {key: (item[:REMINDER_VALUE_LIMIT] if isinstance(item, str) else item)
                for key, item in select(source, fields).items()}

    pointer = bounded(REMINDER_POINTER_FIELDS, value)
    if isinstance(value.get("linked_item"), dict):
        pointer["linked_item"] = bounded(REMINDER_LINK_FIELDS, value["linked_item"])
    return pointer


# An internal id the agent reads in place of nothing: the UUID every UUID-keyed record is keyed by, and the eight
# hexadecimal characters of a timeline entry or question (timeline/filing.py), which no UUID can be confused with.
INTERNAL_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TIMELINE_ID = re.compile(r"[0-9a-f]{8}")
# The operations whose results carry timeline entry and question ids.
TIMELINE_OPERATIONS = frozenset({"timeline_get", "timeline_file", "timeline_file_answer"})
# The answers a program reads, not an agent, so their ids stay whole: the native toolkit helper (``qorqut.agentic.client``)
# compares these with its registration and saves them in the workflow runs it starts.
PROGRAM_OPERATIONS = frozenset({"agentic_access"})
# A field that holds a Task's id is named by that Task's public id, like a Task's own id and the Tasks it names.
TASK_ID_FIELDS = frozenset({"task_id", "task_ids", "parent_task_id", "worker_task_id", "worker_task_ids"})
# A Task read always carries these two; a Task's own id and the Tasks it names sit under these keys.
TASK_OBJECT_FIELDS = frozenset({"title", "status"})
TASK_REFERENCE_FIELDS = frozenset({"id", "parent_id", "blocked_by", "blocks", "blockers"})
# The keys a timeline result carries its entry and question ids under: the state's entries and questions, a page of
# history, the rows a filing wrote, and the ids they removed, answered or repeated.
TIMELINE_ID_FIELDS = frozenset({"id", "removes_id", "question_id", "removed_by", "answer_entry_id", "entry_id", "stands_as",
                                "entries", "questions", "closed"})


def _named_id(operation, key, value, *, task):
    """The kind whose public id names ``value`` under ``key``, or None when it is shown as it is."""
    if operation in PROGRAM_OPERATIONS:
        return None
    # An arbitrary page boundary can leave a UUID as the entire final slice of authored prose.
    if (operation, key) in {("signoffs_get", "brief_text"), ("context_get", "body")}:
        return None
    if key in TASK_ID_FIELDS or (task and key in TASK_REFERENCE_FIELDS):
        return "task"
    if INTERNAL_ID.fullmatch(value):
        return "record"
    if operation in TIMELINE_OPERATIONS and key in TIMELINE_ID_FIELDS and TIMELINE_ID.fullmatch(value):
        return "timeline"
    return None


def _walk(value, key, operation, task, name_of, *, inbox_mail=False):
    """``value`` with each string the walk names replaced; ``name_of(kind, value)`` answers the replacement or None."""
    if isinstance(value, dict):
        # A Task read carries its title and status, and an item names its Task by type: inside either, the id keys name Tasks.
        inside_task = TASK_OBJECT_FIELDS <= value.keys() or value.get("type") == "task"
        arrival = (operation == "inbox_list" and value.get("source_type") == "mail_arrivals"
                   and value.get("event_type") == "new_mail")
        # These are external strings, not Qorqut identifiers, even when a whole header happens to be a UUID.
        return {child_key: (child if child_key in BOUND_PROTECTED_KEYS or
                            (inbox_mail and child_key in {"address", "sender", "subject"})
                            else _walk(child, child_key, operation, inside_task, name_of,
                                       inbox_mail=inbox_mail or (arrival and child_key == "mail")))
                for child_key, child in value.items()}
    if isinstance(value, list):
        return [_walk(item, key, operation, task, name_of, inbox_mail=inbox_mail) for item in value]
    if isinstance(value, str):
        kind = _named_id(operation, key, value, task=task)
        name = name_of(kind, value) if kind is not None else None
        return value if name is None else name
    return value


def internal_ids(value, operation=None):
    """The ``(kind, internal id)`` pairs an agent-facing result shows, each once, in reading order.

    Every 36-character UUID string value is one, at the kind its field names (a Task id field at ``task``, the rest at
    ``record``). A timeline result's eight-hexadecimal entry and question ids are another. Text stays text, and byte
    payloads are not looked at."""
    found, seen = [], set()

    def collect(kind, identity):
        if identity not in seen:
            seen.add(identity)
            found.append((kind, identity))
        return None

    _walk(value, None, operation, False, collect)
    return found


def internal_text_ids(text):
    """The internal ids a host text was written with, each once, in reading order."""
    return [("record", identity) for identity in dict.fromkeys(INTERNAL_ID.findall(text))]


def named(value, names, operation=None):
    """``value`` with every internal id the agent would read replaced by its public id.

    ``names`` is ``{internal id: public id}`` for the pairs ``internal_ids`` finds; a value it does not name is shown as it
    is, so a result never loses an entry to naming. This runs after the operation and before the result is cut for size, so
    the shorter ids are measured as they are sent."""
    if not names:
        return value
    return _walk(value, None, operation, False, lambda kind, identity: names.get(identity))


def named_text(text, names):
    """``text`` a host wrote with internal ids in it, every one replaced by its public id; nothing else in it changes."""
    if not names:
        return text
    return INTERNAL_ID.sub(lambda match: names.get(match.group(0), match.group(0)), text)


class _TextDumper(yaml.SafeDumper):
    pass


def _str_representer(dumper, value):
    # Literal blocks keep multi-line bodies unescaped; the emitter falls back
    # to quoting when the text cannot be a block scalar. YAML normalizes NEL
    # to a line break unless it is escaped in a double-quoted scalar.
    style = '"' if "\x85" in value else "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_TextDumper.add_representer(str, _str_representer)


def serialize(value):
    """One text block per result: compact JSON, or YAML when text detail was chosen.

    Errors and non-text details keep the JSON contract; the YAML rendering is
    the same slimmed envelope without the JSON quoting/escaping cost.
    """
    if isinstance(value, dict) and value.get("response_detail") == "text" and value.get("status") != "error":
        rendered = {key: item for key, item in value.items() if key != "response_detail"}
        return "response_detail: text\n" + yaml.dump(rendered, Dumper=_TextDumper,
            sort_keys=False, allow_unicode=True, width=100000)
    return json.dumps(value, separators=(",", ":"))


# A harness refuses a tool result above its own size limit and hands the agent a file path instead of an answer; the
# smallest result refused so far was 52,551 characters and the largest accepted 46,419. Results are cut below that here,
# where the cut can say what is missing and how to read it.
RESULT_CHARACTER_BUDGET = 40_000
RESULT_NOTICE_ROOM = 2_500
# Bytes an agent reads by range and reassembles; shortening them would corrupt the file. They are never measured or cut.
BOUND_PROTECTED_KEYS = frozenset({"content_base64", "_mcp_images"})
# Arguments that make a read smaller, in the order an agent should reach for them.
NARROWING_ARGUMENTS = ("limit", "cursor", "position", "offset", "projection", "response_detail", "text_limit", "max_chars",
    "text_cursor", "history_limit", "history_cursor", "sections", "tool_names", "columns", "fields", "state", "since",
    "until", "hours", "q", "query", "search")
BOUND_NOTICE_KEY = "result_cut"
_CUT_TEXT_FLOOR = 400
_CUT_MARK = " …[cut: see result_cut]"


def _unprotected(value):
    if isinstance(value, dict):
        return {key: _unprotected(item) for key, item in value.items() if key not in BOUND_PROTECTED_KEYS}
    if isinstance(value, list):
        return [_unprotected(item) for item in value]
    return value


def _json_size(value):
    return len(json.dumps(value, separators=(",", ":"), default=str))


def _path(steps):
    return "".join(f"[{step}]" if isinstance(step, int) else ("." if index else "") + str(step)
                   for index, step in enumerate(steps))


def _largest(value):
    """The largest list of several entries and the largest text below ``value``, each with where it sits."""
    best_list, best_text = None, None
    stack = [(value, (), None, None)]
    while stack:
        item, where, holder, key = stack.pop()
        if isinstance(item, dict):
            stack.extend((child, (*where, name), item, name)
                         for name, child in item.items() if name not in BOUND_PROTECTED_KEYS and name != BOUND_NOTICE_KEY)
        elif isinstance(item, list):
            if len(item) > 1:
                size = _json_size(item)
                if best_list is None or size > best_list[0]:
                    best_list = (size, where, holder, key)
            stack.extend((child, (*where, index), item, index) for index, child in enumerate(item))
        elif isinstance(item, str) and holder is not None and len(item) > _CUT_TEXT_FLOOR:
            if best_text is None or len(item) > best_text[0]:
                best_text = (len(item), where, holder, key)
    return best_list, best_text


def _bounded_inbox_page(original, data):
    """Keep the cursor and the mail index consistent with exactly the prefix sent to the agent."""
    items = data.get("items", [])
    trimmed = len(items) < len(original.get("items", []))
    if trimmed and items and isinstance(items[-1], dict) and isinstance(items[-1].get("id"), int):
        # inbox_list.after is exclusive. The underlying page's cursor skips any unseen rows at its tail.
        data["next_cursor"] = items[-1]["id"]
    for index, item in enumerate(items):
        mail = item.get("mail") if isinstance(item, dict) else None
        if isinstance(mail, dict):
            before = original["items"][index]["mail"]
            _count_inbox_headers(mail)
            if ((mail["shown"] < before["shown"] or len(mail["mailboxes"]) < len(before["mailboxes"]))
                    and isinstance(item.get("id"), int) and item["id"] > 0):
                mail["read"] = {"operation": "inbox_list",
                    "arguments": {"after": item["id"] - 1, "limit": 1, "response_detail": "text"}}
    return trimmed


def bound(value, *, narrowing=(), budget=RESULT_CHARACTER_BUDGET, operation=None):
    """``value`` as it fits the result size limit, and what was cut (``None`` when nothing was).

    The largest list loses entries from its end and the largest text loses its tail, largest first, until the result
    fits. Every cut is named in ``result_cut`` with how much was returned of how much, so a shortened result never reads
    as a complete one. This is presentation only: it runs after the operation, including an idempotent replay, and never
    touches what a write stored. Attachment and image bytes are left whole.
    """
    if not isinstance(value, dict):
        return value, None
    measured = _unprotected(value)
    full = len(serialize(measured))
    if full <= budget:
        return value, None
    # A brief can exceed the budget even in text detail. Restart from zero
    # instead of trying to splice a cut marker into the submitted Markdown.
    data = value.get("data")
    compact_inbox = (operation == "inbox_list" and value.get("response_detail") in {"compact", "text"}
                     and isinstance(data, dict) and isinstance(data.get("items"), list))
    signoff = data.get("signoff") if isinstance(data, dict) else None
    brief = isinstance(signoff, dict) and signoff.get("operation_name") == "brief_submit" and "brief_cursor" in narrowing
    recovery = {"narrow_with": [name for name in NARROWING_ARGUMENTS if name in narrowing],
                "note": instruction_text('mcp-presentation-result-cut-to-fit-the-size-limit')}
    if brief:
        recovery = {"narrow_with": ["brief_cursor"], "retry": {"brief_cursor": "start"},
                    "note": "Discard the partial brief. Repeat signoffs_get with the same signoff_id and "
                            "brief_cursor='start', then follow brief_page.next_cursor to the end."}
    elif "max_chars" in narrowing and isinstance(data, dict) and isinstance(data.get("document"), dict):
        # next_cursor points beyond the original page, including the part the transport removed.
        recovery["note"] = ("Repeat this document read with the same input cursor and a smaller max_chars. "
                            "Use next_cursor only after receiving an uncut page.")
    elif compact_inbox:
        recovery["note"] = ("Follow any next_cursor as after to continue the inbox. For shortened details, use "
                            "the original after and a smaller event limit or follow mail.read as a standalone call, "
                            "keeping the same scope. "
                            "The mail notice is a sample; other headers are in the authorized mailbox.")
    # Text detail is measured as the YAML it is sent as; cuts are sized on the JSON form and scaled by this ratio.
    ratio = full / max(_json_size(measured), 1)
    work = copy.deepcopy(value)
    lists, texts = {}, {}
    target = budget - RESULT_NOTICE_ROOM
    for _ in range(3):
        for _ in range(40):
            size = _json_size(_unprotected(work)) * ratio
            if size <= target:
                break
            excess = int((size - target) / ratio) + 1
            biggest_list, biggest_text = _largest(work)
            if biggest_list and (biggest_text is None or biggest_list[0] >= biggest_text[0]):
                list_size, where, holder, key = biggest_list
                items, kept, room = holder[key], 0, list_size - excess
                used = 2
                for item in items:
                    used += _json_size(item) + 1
                    if used > room and kept:
                        break
                    kept += 1
                kept = max(1, min(kept, len(items) - 1))
                lists.setdefault(where, len(items))
                holder[key] = items[:kept]
            elif biggest_text:
                length, where, holder, key = biggest_text
                kept = max(_CUT_TEXT_FLOOR // 2, length - excess - 80)
                if kept >= length:
                    break
                texts.setdefault(where, length)
                holder[key] = holder[key][:kept].removesuffix(_CUT_MARK) + _CUT_MARK
            else:
                break
        inbox_trimmed = compact_inbox and _bounded_inbox_page(data, work["data"])
        notice = {"reason": "result_too_large", "full_characters": full, "limit": budget,
            "lists": [{"path": _path(where), "returned": len(_at(work, where)), "of": total} for where, total in lists.items()
                      if _at(work, where) is not None],
            "texts": [{"path": _path(where), "returned_characters": len(_at(work, where)) - len(_CUT_MARK), "of_characters": total}
                      for where, total in texts.items() if _at(work, where) is not None],
            **recovery}
        if inbox_trimmed:
            notice["retry"] = {"limit": len(work["data"]["items"])}
        elif not compact_inbox and "limit" in narrowing and notice["lists"]:
            notice["retry"] = {"limit": min(row["returned"] for row in notice["lists"])}
        notice = {key: item for key, item in notice.items() if item != []}
        # The notice comes before the data, so a reader meets it before the shortened lists and texts.
        result = {**{key: work[key] for key in ("status",) if key in work}, BOUND_NOTICE_KEY: notice,
                  **{key: item for key, item in work.items() if key != "status"}}
        if len(serialize(_unprotected(result))) <= budget:
            return result, notice
        target = int(target * 0.8)
    # Nothing left to shorten sensibly: say what the result holds instead of sending something a harness will refuse.
    outline = ({key: {"characters": _json_size(_unprotected(item))} for key, item in data.items()}
               if isinstance(data, dict) else {"characters": full})
    if compact_inbox:
        recovery.update(retry={"limit": 1}, note="No inbox events were delivered. Do not advance the cursor. "
                        "Repeat with the same input after and scope, using limit=1. "
                        "If one event is still too large, try response_detail=text.")
    notice = {"reason": "result_too_large", "full_characters": full, "limit": budget, "outline": outline, **recovery}
    kept = {key: item for key, item in value.items() if key not in ("data", "status")}
    return {**{key: value[key] for key in ("status",) if key in value}, BOUND_NOTICE_KEY: notice, **kept, "data": {}}, notice


def _at(value, path):
    """The entry a cut path names, or ``None`` when an earlier cut removed it."""
    for step in path:
        try:
            value = value[step]
        except (KeyError, IndexError, TypeError):
            return None
    return value


def finalize(value):
    """Strip correlation/refresh scaffolding from successful wire envelopes.

    Errors keep their correlation ID and full envelope; a true refresh signal
    keeps its configuration revision. Applies to the MCP wire only.
    """
    if not isinstance(value, dict) or value.get("status") == "error":
        return value
    slimmed = dict(value)
    slimmed.pop("request_id", None)
    if not slimmed.get("context_refresh_required"):
        slimmed.pop("configuration_revision", None)
        slimmed.pop("context_refresh_required", None)
    if not slimmed.get("warnings"):
        slimmed.pop("warnings", None)
    data = slimmed.get("data")
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        rows = [{**row, "result": finalize(row["result"])}
                if isinstance(row.get("result"), dict) and "status" in row["result"] else row
                for row in data["results"] if isinstance(row, dict)]
        if len(rows) == len(data["results"]):
            slimmed["data"] = {**data, "results": rows}
    return slimmed


def split_detail(name, arguments):
    if not isinstance(arguments, dict):
        raise DomainError("validation_error", "Operation arguments must be an object")
    arguments = dict(arguments)
    if "response_detail" not in arguments:
        return arguments, "compact"
    if name not in COMPACT_OPERATIONS:
        raise DomainError("validation_error", "response_detail is not supported by this operation")
    detail = arguments.pop("response_detail")
    choices = (CONFIG_DETAIL_SCHEMA["enum"] if name == "agent_config_get"
               else SUMMARY_DETAIL_SCHEMA["enum"] if name in SUMMARY_OPERATIONS
               else DETAIL_SCHEMA["enum"])
    if detail not in choices:
        raise DomainError("validation_error", "response_detail must be " + ", ".join(choices))
    return arguments, detail


def split_tool_names(name, arguments, detail):
    """Transport selection never enters domain arguments or grants a capability."""
    arguments = dict(arguments)
    if "tool_names" not in arguments:
        return arguments, None
    names = arguments.pop("tool_names")
    if (name != "agent_config_get" or detail not in {"compact", "context"} or not isinstance(names, list)
            or not 1 <= len(names) <= 20
            or any(not isinstance(item, str) or len(item) > 100 or not re.fullmatch(r"[a-z][a-z0-9_]*", item) for item in names)
            or len(set(names)) != len(names)):
        raise DomainError("validation_error", "tool_names requires 1–20 unique operation names on compact/context agent_config_get")
    return arguments, names


def bounded_preview_value(value):
    if isinstance(value, (list, tuple)) and len(value) > 20:
        return {"omitted_entries": len(value), "read": "response_detail=full"}
    if isinstance(value, dict) and len(value) > 20:
        return {"omitted_keys": len(value), "read": "response_detail=full"}
    if isinstance(value, str) and len(value) > 2000:
        return {"omitted_chars": len(value), "head": value[:200], "read": "response_detail=full"}
    return value


def preview_change(change):
    """One encoding per change: diffs for text, changed fields for structures."""
    if not isinstance(change, dict):
        return change
    if change.get("kind") == "text" and change.get("diff") is not None:
        if change.get("before") == change.get("after"):
            return {**{key: change[key] for key in ("resource", "kind") if key in change}, "unchanged": True}
        return {key: item for key, item in change.items() if key not in ("before", "after")}
    if change.get("kind") == "structured" and isinstance(change.get("fields"), list):
        fields = [{**field, "before": bounded_preview_value(field.get("before")),
                   "after": bounded_preview_value(field.get("after"))}
                  for field in change["fields"]
                  if not (isinstance(field, dict) and field.get("before") == field.get("after"))]
        return {**change, "fields": fields}
    return change


def _bounded_names(names, limit):
    names = list(names)
    return [*names[:limit], f"+{len(names) - limit} more"] if len(names) > limit else names


def signoff_attention(value):
    """The few attention settings a Signoff read answers with: what the owner is told, why, by when, and an owner snooze.

    ``signoffs_attention_set`` takes these flags back complete, so a read keeps exactly them; the reminder schedule,
    the priority attribution and the row's own id and timestamps are not settings and stay in the full-detail read.
    """
    if not isinstance(value, dict):
        return value
    kept = {key: value[key] for key in SIGNOFF_ATTENTION_FLAGS if key in value}
    for key in SIGNOFF_ATTENTION_TERMS:
        if value.get(key) not in (None, "", False):
            kept[key] = value[key]
    return kept


def _signoff_field_value(key, value):
    """Bound one Signoff field value to ``SIGNOFF_FIELD_VALUE`` characters, pointing longer values to full detail."""
    if isinstance(value, str):
        if len(value) <= SIGNOFF_FIELD_VALUE:
            return {key: value}
        return {key: value[:SIGNOFF_FIELD_VALUE],
                f"{key}_cut": {"characters": len(value), "read": "response_detail=full"}}
    if isinstance(value, (list, dict)):
        encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        if len(encoded) <= SIGNOFF_FIELD_VALUE:
            return {key: value}
        return {key: {"characters": len(encoded), "read": "response_detail=full"}}
    return {key: value}


def signoff_change(change):
    """One line for one prepared change: the record it moves, each changed field's path and bounded new value, or how much text changed.

    Before values and values longer than ``SIGNOFF_FIELD_VALUE`` stay in the full-detail read; an unchanged change
    is marked as such rather than losing its place in the count."""
    if not isinstance(change, dict):
        return change
    raw_fields = change.get("fields")
    if change.get("kind") == "structured" and isinstance(raw_fields, list):
        fields = [field for field in raw_fields
                  if isinstance(field, dict) and field.get("before") != field.get("after")]
    else:
        change = preview_change(change)
        fields = ([field for field in change["fields"] if isinstance(field, dict)]
                  if isinstance(change.get("fields"), list) else None)
    resource = change.get("resource") if isinstance(change.get("resource"), dict) else {}
    line = {key: resource[key] for key in ("label", "resource_type", "resource_id") if key in resource}
    if "kind" in change:
        line["kind"] = change["kind"]
    if fields is not None:
        entries = [{"path": field.get("path"), **_signoff_field_value("after", field.get("after"))}
                   for field in fields]
        line["fields"] = _bounded_names(entries, SIGNOFF_CHANGE_FIELDS)
    elif isinstance(change.get("diff"), str):
        line["changed_lines"] = sum(1 for row in change["diff"].splitlines()
                                    if row[:1] in "+-" and not row.startswith(("+++", "---")))
    if change.get("unchanged"):
        line["unchanged"] = True
    return {key: item for key, item in line.items() if item not in (None, "", [])}


def signoff_preview(value):
    """A prepared proposal as a count, one line per change, and how to read it whole.

    An input request's preview only repeats the title, explanation and submitted form the read already carries once, so
    it is left out rather than summarized; nothing is lost with it."""
    if not isinstance(value, dict):
        return value
    changes, effects = value.get("changes"), value.get("effects")
    if not isinstance(changes, list):
        return {}
    result = {"change_count": len(changes),
              "changes": [signoff_change(change) for change in changes[:SIGNOFF_CHANGES]],
              "read": SIGNOFF_PREVIEW_MORE}
    if value.get("not_before"):
        result["not_before"] = value["not_before"]
    if isinstance(effects, list) and effects:
        # Effects are one-line consequences the proposer wrote, not history: all of them, bounded with their count.
        result["effects"] = _bounded_names(effects, SIGNOFF_CHANGES)
    return result


def signoff_form(value):
    """The submitted form as the owner was asked it: the question text, the choices, and each draft field's label and bounded value.

    Choice explanations, selection policy, and explanations or draft values beyond their compact bounds stay in the
    full-detail read; what the owner returned is in the decision."""
    if not isinstance(value, dict):
        return value
    kept = {key: value[key] for key in ("kind", "audience", "title", "explanation", "tab") if value.get(key) not in (None, "")}
    if isinstance(value.get("choices"), list) and value["choices"]:
        kept["choices"] = [select(choice, SIGNOFF_CHOICES) if isinstance(choice, dict) else choice for choice in value["choices"]]
    if isinstance(value.get("questions"), list):
        kept["questions"] = [{key: item for key, item in
                              {"id": question.get("id"), "prompt": question.get("prompt"),
                               "choices": [select(choice, SIGNOFF_CHOICES) if isinstance(choice, dict) else choice
                                           for choice in question.get("choices") or []]}.items()
                              if item not in (None, "")}
                             for question in value["questions"] if isinstance(question, dict)]
    if isinstance(value.get("draft_fields"), list):
        kept["draft_fields"] = [
            {**select(field, SIGNOFF_CHOICES),
             **(_signoff_field_value("value", field["value"]) if "value" in field else {})}
            if isinstance(field, dict) else field
            for field in value["draft_fields"]]
    cut_text(kept, "explanation", SIGNOFF_EXPLANATION)
    kept["read"] = SIGNOFF_FORM_MORE
    return kept


def submission_receipt(name, submission):
    """Carry the next write's identifiers, without replaying the frozen proposal on each transition."""
    receipt = select(submission, ("id", "signoff_id"))
    state = submission["processing"]
    processing = select(state, ("status", "generation", "lease_until", "handled_at", "blocker"))
    if name == "signoffs_submission_claim":
        # Preserve the exact owner response and previously persisted interpretation on takeover.
        receipt.update(select(submission, ("input_kind", "payload")))
        # A takeover may follow a partially handled or reopened submission. The
        # already-persisted dispositions (including no_action reasons) must be
        # copied exactly; the handler is not free to invent replacements.
        processing.update(select(state, ("clauses", "dispositions")))
    elif name == "signoffs_submission_resolve":
        # In request order. The agent already has the text it submitted.
        processing["clauses"] = [select(c, ("id", "kind", "followup_key")) for c in state.get("clauses") or ()]
    elif name == "signoffs_submission_handle":
        processing["dispositions"] = [select(d, ("clause_id", "kind", "ref", "reply_id", "reason"))
                                       for d in state.get("dispositions") or ()]
    receipt["processing"] = {k: v for k, v in processing.items() if v is not None}
    return receipt


def signoff_detail(value):
    """A Signoff read: the bindings and the owner's decision whole, the proposal and form bounded, once.

    ``payload_hash`` and the proposal/status revisions stay because ``signoffs_reject``,
    ``signoffs_input_answer_delegated`` and a platform approval pass them back; ``decision`` stays whole because it is
    the owner's own answer. What repeats another field (the review project beside its scope, the affected scope, the
    proposer's two id spellings) and what only the full read needs are left to ``response_detail=full``."""
    if not isinstance(value, dict):
        return value
    result = {**value, "state": shown_state(value)}
    for key in ("updated_sequence", "operation_version", "expected_targets",
                "proposer_principal_id", "initiated_by_principal_id", "review_project_id"):
        result.pop(key, None)
    if result.get("affected_scope") == result.get("review_scope"):
        result.pop("affected_scope", None)
    if isinstance(value.get("execution"), dict) and "error" not in value["execution"]:
        result.pop("execution", None)
    if isinstance(value.get("attention"), dict):
        result["attention"] = signoff_attention(value["attention"])
    if isinstance(value.get("preview"), dict):
        result["preview"] = signoff_preview(value["preview"])
    if value.get("operation_name") == "brief_submit" and isinstance(value.get("input"), dict):
        # For a handoff the explanation is the document. Keep it out of the
        # generic form preview so only the recoverable wire bound can cut it.
        result["input"] = {**select(value["input"], ("kind", "title", "explanation")), "read": SIGNOFF_FORM_MORE}
    elif isinstance(value.get("input"), dict):
        result["input"] = signoff_form(value["input"])
    elif "input" in result:
        # Only an input request carries a submitted form; a prepared proposal has none, and absence says so.
        result.pop("input")
    history = value.get("draft_history")
    if isinstance(history, dict) and isinstance(history.get("items"), list):
        # The current saved version stays in draft_review; older ones are history: their count and the next cursor.
        result["draft_history"] = {"count": len(history["items"]),
            **({"next_before": history["next_before"]} if history.get("next_before") else {}),
            "read": SIGNOFF_HISTORY_MORE}
    return result


def signoff_full(value):
    """Leave out exact copies of the form from a full Signoff read's preview.

    The stored preview repeats the form and explanation that ``signoff.input`` already carries;
    the dashboard reads its own HTTP route, so agents do not need these copies.
    """
    if not isinstance(value, dict):
        return value
    value = {**value, "state": shown_state(value)}
    preview = value.get("preview")
    if not isinstance(preview, dict):
        return value
    form = value.get("input")
    removed = []
    updated = dict(preview)
    if "input" in updated and "input" in value and updated["input"] == value["input"]:
        updated.pop("input")
        removed.append("input")
    if ("explanation" in updated and isinstance(form, dict) and "explanation" in form
            and updated["explanation"] == form["explanation"]):
        updated.pop("explanation")
        removed.append("explanation")
    if not removed:
        return value
    updated["same_as_signoff"] = removed
    return {**value, "preview": updated}


def elide(value, *, preserved_keys=ELIDE_PRESERVED_KEYS):
    """Drop empty/default fields from a compact projection; absence means default."""
    if isinstance(value, dict):
        slimmed = {}
        for key, child in value.items():
            if key in preserved_keys:
                if child is not None or key != "output":        # nothing was returned; what is in one stands as it is
                    slimmed[key] = child
                continue
            child = elide(child, preserved_keys=preserved_keys)
            if child is None or child == "" or (isinstance(child, (list, dict, tuple)) and not child):
                continue
            if child is False and key in ELIDE_FALSE_KEYS:
                continue
            slimmed[key] = child
        return slimmed
    if isinstance(value, (list, tuple)):
        return [elide(item, preserved_keys=preserved_keys) for item in value]
    return value


def split_sections(name, arguments, detail):
    """Transport selection of mandatory-rule sections; never a domain argument."""
    arguments = dict(arguments)
    if "sections" not in arguments:
        return arguments, None
    sections = arguments.pop("sections")
    if (name != "agent_config_get" or detail != "context" or not isinstance(sections, list)
            or not 1 <= len(sections) <= 20
            or any(not isinstance(item, str) or not 1 <= len(item) <= 120 for item in sections)
            or len(set(sections)) != len(sections)):
        raise DomainError("validation_error", "sections requires 1-20 unique section titles on context agent_config_get")
    return arguments, sections


def sectioned_context(mandatory, requested):
    """Named sections verbatim plus a hash manifest of everything omitted.

    Nothing is silently hidden: bundle_hash still covers the whole rendered
    bundle, and every omitted section is named with its own hash and size.
    """
    rendered = mandatory.get("rendered") or ""
    parts = re.split(r"(?m)^(?=## )", rendered)
    preamble, sections = parts[0], parts[1:]
    matched, included, omitted = set(), [], []
    for part in sections:
        title = part.splitlines()[0][3:].strip()
        if title in requested:
            matched.add(title)
            included.append(part)
        else:
            omitted.append({"section": title, "sha256": hashlib.sha256(part.encode()).hexdigest(),
                            "characters": len(part)})
    result = select(mandatory, ("bundle_hash", "character_count"))
    result["rendered"] = preamble + "".join(included)
    result["omitted_sections"] = omitted
    unknown = [title for title in requested if title not in matched]
    if unknown:
        result["unknown_sections"] = unknown
    return result


def task_receipt_value(value):
    """A value this call set, as stored. Prose the caller already has is reported by its size rather than
    repeated, and lists or maps a receipt cannot carry whole name how to read them in full."""
    if isinstance(value, str) and len(value) > TASK_RECEIPT_TEXT_LIMIT:
        return {"characters": len(value), "read": "response_detail=full"}
    return bounded_preview_value(value)


def task_receipt(name, task, arguments):
    """One Task write's receipt, built from the returned record and the call's own arguments.

    The identity and state a caller carries into its next call stay whole; the fields the call
    set show the stored value (an asked-for snooze time as it was kept, holders and parent as
    names beside their ids), and long authored values are bounded with the way to read them.
    Other fields stay out of the receipt and can be read through detail="full"; comments and settled outcomes require
    their own selections on an agent Task read.
    """
    arguments = arguments if isinstance(arguments, dict) else {}
    changes = arguments.get("changes") if isinstance(arguments.get("changes"), dict) else {}
    set_fields = set(arguments) if name == "tasks_create" else set(changes)
    if name == "tasks_assign":
        set_fields.add("assignee_ids")
    elif name == "tasks_complete":
        set_fields.add("status")            # completion defaults to done
        if "result" in arguments:
            set_fields.add("status_line")   # the outcome becomes the status line
    receipt = select(task, ("id", "revision", "status"))
    receipt["work_status"] = task.get("work_status") or task.get("status")
    for field in TASK_RECEIPT_STATE:
        if task.get(field):
            receipt[field] = task[field]
    if task.get("input_requests") and "input_version" in task:
        receipt["input_version"] = task["input_version"]
    for argument, field in TASK_WRITE_FIELDS:
        if argument in set_fields:
            receipt[field] = task_receipt_value(task.get(field))
    if isinstance(changes.get("related_task"), dict):
        # The link is validated as prepared, so its own answer is the effect; the record only pages links.
        receipt["related_task"] = select(changes["related_task"], ("task_id", "project_id", "linked"))
    if name == "tasks_create":
        receipt.update(select(task, ("title", "project_id", "project_name")))
        receipt["assignees"] = task.get("assignees") or []
        if task.get("workers"):
            receipt["workers"] = task["workers"]
    elif name == "tasks_outcome_report":
        # Keep the reported item first, with what the report changed, even if a huge sibling list hits the wire bound.
        # With an older or unrecognized receipt, keep the whole Task rather than guess which outcome was changed.
        outcomes, identity = task.get("outcomes"), arguments.get("outcome_id")
        if not task.get("id") or not identity or not isinstance(outcomes, list):
            return task
        if not all(isinstance(row, dict) and {"id", "revision", "state"} <= row.keys() for row in outcomes):
            return task
        changed = next((row for row in outcomes if row["id"] == identity), None)
        if changed is None:
            return task
        diagnostics = ("warning", "warnings", "error", "errors")
        receipt.update(select(task, ("title", "project_id", "blocked_by", "blockers", *diagnostics)))
        sent = {"evidence_reference": arguments.get("reference"), "evidence_label": arguments.get("label")}
        receipt["outcomes"] = [{key: item for key, item in changed.items()
                                if key not in TASK_REPORT_KNOWN and (key not in sent or item != sent[key])}] + [
            select(row, ("id", "revision", "state", *diagnostics)) for row in outcomes if row is not changed]
    elif name == "tasks_assign":
        receipt["assignees"] = task.get("assignees") or []
    if any(key in arguments for key in TASK_NOTE_ARGUMENTS):
        notes = task.get("notes") if isinstance(task.get("notes"), list) else []
        if notes and isinstance(notes[0], dict):
            # The newest comment is this write's own entry; the older ones stay in the record.
            receipt["note"] = select(notes[0], ("id", "created_at"))
            if "note_count" in task:
                receipt["note_count"] = task["note_count"]
    if name == "tasks_complete" and arguments.get("children") == "close":
        children = [select(child, ("id", "title", "status")) for child in task.get("children") or ()
                    if isinstance(child, dict)]
        if children:
            receipt["children"] = children[:TASK_RECEIPT_CHILD_LIMIT]
            if len(children) > TASK_RECEIPT_CHILD_LIMIT:
                receipt["children_more"] = len(children) - TASK_RECEIPT_CHILD_LIMIT
            if task.get("children_has_more"):
                receipt["children_has_more"] = True
    return receipt


def drop_handover_index(data):
    """``data`` of a Task write's receipt without ``handover_notes``, by which a read picks among older notes: a receipt
    shows none. The list stays where it names the note this call wrote, which says that it is a handover note."""
    note = data["task"].get("note")
    if not (isinstance(note, dict) and note.get("id") in data.get("handover_notes", ())):
        data.pop("handover_notes", None)


def row_text(value, limit=ROW_TEXT):
    return bounded_text(value, limit)[0]


def schedule_row(value):
    """One schedule of a list: what it is, when it runs next, its state and the ids its tools take."""
    row = select(value, SCHEDULE_ROW_FIELDS)
    action, reminder = value.get("action"), value.get("reminder")
    if isinstance(reminder, dict):
        # A reminder is named by the start of its text, and its schedule's id is its reminder id.
        row["name"] = row_text(reminder.get("text"))
        row["reminder"] = {key: item for key, item in select(reminder, SCHEDULE_REMINDER_FIELDS).items() if item}
        if isinstance(reminder.get("linked_item"), dict):
            row["reminder"]["linked_item"] = select(reminder["linked_item"], ("type", "id"))
        elif reminder.get("link_available") is False:
            row["reminder"]["link_available"] = False
    elif isinstance(action, dict):
        row["action"] = {key: row_text(item) for key, item in action.items() if key != "title" or item != row.get("name")}
    if value.get("tasks"):
        row["tasks"] = value["tasks"]      # the same links, with title and state
        row.get("action", {}).pop("task_ids", None)
    if isinstance(value.get("routine"), dict):
        row["routine"] = select(value["routine"], SCHEDULE_ROUTINE_FIELDS)
    if isinstance(value.get("approval"), dict):
        row["approval"] = select(value["approval"], ("signoff_id",))
    return row


def schedule_firings(firings):
    """Every firing with its outcome; what the session it started last said is given for the newest one."""
    shown = []
    for firing in firings:
        firing = {key: item for key, item in firing.items() if key not in ("schedule_id", "wall_slot")}
        session = firing.get("session")
        if isinstance(session, dict):
            if firing.get("produced_ref") == {"session_id": session.get("id")}:
                firing.pop("produced_ref")
            if shown:
                firing["session"] = select(session, ("id", "state", "end_reason"))
        shown.append(firing)
    return shown


def session_row(value):
    """One session of its manager's list, without the manager's own id, and with the time it started only where that is not
    the minute it was created."""
    at_once = str(value.get("started_at"))[:16] == str(value.get("created_at"))[:16]
    return {key: item for key, item in value.items() if key != "manager_id" and not (key == "started_at" and at_once)}


def session_detail(value):
    """One session: its record, its brief and its newest update whole, the older updates as kind and time with what they
    delivered."""
    session = session_row(value)
    updates = session.get("updates")
    if isinstance(updates, list) and updates:
        session.pop("last_update", None)            # the newest update
        session["updates"] = [{key: item for key, item in updates[0].items() if key != "session_id"}] + [
            select(update, ("kind", "created_at", "output")) for update in updates[1:]]
        if len(updates) > 1:
            session["updates_read"] = "response_detail=full returns the text of the older ones"
    return session


def table_row(value):
    """One table of a list, its columns as ``{id: name}``."""
    row = select(value, TABLE_INDEX_FIELDS)
    if isinstance(value.get("columns"), list):
        row["columns"] = {column["id"]: column["name"] for column in value["columns"]}
    return row


def table_cells(rows):
    """``(rows, count)``: the rows with every long text cell cut to its start, and how many cells that were."""
    count, shown = 0, []
    for row in rows:
        if isinstance(row.get("cells"), dict):
            cells = {key: bounded_text(item, TABLE_CELL_TEXT) for key, item in row["cells"].items()}
            count += sum(cut for _, cut in cells.values())
            row = {**row, "cells": {key: item for key, (item, _) in cells.items()}}
        shown.append(row)
    return shown, count


def description(name):
    if name in TASK_WRITES or name == "tasks_list":
        return instruction_text('mcp-presentation-returns-a-compact-task-index-receipt-tasks')
    if name == "tables_rows_write":
        return instruction_text('mcp-presentation-returns-row-ids-revisions-not-echoed-cells')
    if name == "agent_config_get":
        return instruction_text('mcp-presentation-compact-identity-scope-by-default-response-detail')
    if name == "signoffs_list":
        return instruction_text('mcp-presentation-compact-status-attention-index-signoffs-get-reads')
    if name == "signoffs_get":
        return instruction_text('mcp-presentation-decision-bindings-and-approval-evidence-are-complete')
    if name == "inbox_list":
        return (instruction_text('mcp-presentation-compact-index-omitted-fields-are-empty-or')
                + " has_owner_note flags an acknowledgment that needs a note reference; its absence does not rule out owner text."
                + " An event already shown in this conversation and unchanged comes back as one line; read it with event_id for the full entry.")
    if name in SIGNOFF_COMPLETION_WRITES or name in SUBMISSION_WRITES:
        return instruction_text('mcp-presentation-returns-a-short-decision-execution-receipt-approval')
    if name == "agents_message_send":
        return instruction_text('mcp-presentation-returns-a-delivery-receipt-message-thread-event')
    if name == "signoffs_input_create":
        return instruction_text('mcp-presentation-returns-the-created-signoff-s-status-index')
    if name in SUMMARY_OPERATIONS:
        return instruction_text('mcp-presentation-compact-index-by-default-response-detail-summary')
    if name == "tasks_get":
        return instruction_text('mcp-presentation-decision-view-of-one-task-identity-revision')
    if name == "schedules_list":
        return (" Short rows, texts cut to their start. A reminder is named by its text; its id is also its reminder_id. "
                "schedules_get returns one schedule whole.")
    if name == "schedules_get":
        return " Older firings give only the id and state of their session; response_detail=full returns its last update too."
    if name == "sessions_get":
        return " Older updates give only kind, time and output; response_detail=full returns their text."
    if name == "tables_list":
        return " Columns are {id: name}; tables_get returns their types and the rest."
    if name == "tables_rows_list":
        return (" With more than %d rows, text cells are cut to %d characters; ask for columns, narrow with equals or query, or "
                "use response_detail=full to read them whole." % (TABLE_WHOLE_ROWS, TABLE_CELL_TEXT))
    if name == "tasks_overview":
        return instruction_text('mcp-presentation-holder-index-each-holder-s-counts-and-first')
    if name == "work_review_get":
        return instruction_text('mcp-presentation-work-review-compact-newest-items-and-counts')
    if name == "operations_describe":
        return instruction_text('mcp-presentation-multiple-names-return-availability-mode-description-name')
    if name in INDEX_READS or name in ELIDE_ONLY_READS:
        return instruction_text('mcp-presentation-compact-index-omitted-fields-are-empty-or')
    return ""


def _signoff_completion(signoff):
    """A decision receipt, not another delivery of the reviewed proposal.

    Keep execution separate from decision state. Execution errors/results and
    decision message references are retained even when that exceeds the normal
    small success receipt. Read tools and canonical/HTTP results stay complete.
    """
    result = select(signoff, ("id", "proposal_revision", "status_revision",
        "state", "decision_state", "execution_state"))
    result["state"] = shown_state(signoff)
    for key in ("error", "apply_result"):
        if signoff.get(key) is not None:
            result[key] = signoff[key]
    decision = signoff.get("decision")
    if isinstance(decision, dict) and decision.get("message_id"):
        result["decision_message_id"] = decision["message_id"]
    return result


def _checkpoint_identity(issue):
    """Return only an explicitly authoritative finding identity."""
    if not isinstance(issue, dict):
        return None
    for key in ("finding_id", "check_key", "identity"):
        value = issue.get(key)
        if isinstance(value, (str, int)) and value != "":
            return (key, value)
    return None


def _activity_work_item(item):
    if not isinstance(item, dict):
        return item
    # Keep attribution, task identity and the actionable state. Expanded
    # blocker records remain available from the existing detailed read.
    return select(item, ("project_id", "project_slug", "task_id", "title", "task_status",
        "summary", "blocked", "blocked_reason"))


def _activity_summary(data):
    agents = []
    for agent in data.get("agents", []):
        if not isinstance(agent, dict):
            agents.append(agent)
            continue
        row = select(agent, ("agent_id", "name", "role_id", "project_id",
            "project_slug", "state", "last_seen_at", "inbox"))
        sessions = []
        findings = {}
        identities_available = True
        for session in agent.get("sessions", []):
            checkpoint = session.get("checkpoint") if isinstance(session, dict) else None
            issues = checkpoint.get("issues") if isinstance(checkpoint, dict) else None
            for issue in issues if isinstance(issues, list) else []:
                identity = _checkpoint_identity(issue)
                if identity is None or (identity in findings and findings[identity] != issue):
                    identities_available = False
                else:
                    findings[identity] = issue
        for session in agent.get("sessions", []):
            if not isinstance(session, dict):
                sessions.append(session)
                continue
            checkpoint = session.get("checkpoint")
            session_view = select(session, ("session_id", "runtime", "state", "last_seen_at",
                "work_revision", "inbox_owner", "work_stale"))
            # The list is bounded and may already be authorization-filtered by
            # the domain. It is useful current-work information, never a safe
            # replacement payload for agent_work_update.
            session_view["items"] = [_activity_work_item(item) for item in session.get("items", [])]
            if isinstance(checkpoint, dict):
                checkpoint_view = select(checkpoint, ("state", "last_checked_at", "outstanding_count"))
                issues = checkpoint.get("issues")
                if isinstance(issues, list):
                    # Keep the session's checkpoint state, and keep findings
                    # here when identity is unavailable rather than hiding an
                    # unresolved observation.
                    if not identities_available:
                        checkpoint_view["issues"] = issues
                session_view["checkpoint"] = checkpoint_view
            sessions.append(session_view)
        row["sessions"] = sessions
        row["work_items_complete"] = False
        row["work_items_replacement_safe"] = False
        row["not_included"] = ["expanded blocker records", "complete checkpoint inventory"]
        if identities_available:
            row["checkpoint_findings"] = {
                "items": list(findings.values()), "complete": False,
                "note": "bounded observations; not a complete inventory",
            }
        else:
            row["checkpoint_findings"] = {
                "not_included": "not deduplicated; finding identities were unavailable or observations differed; session findings retained"
            }
        agents.append(row)
    return {**data, "agents": agents}


def _session_bound(data):
    """Each agent's newest ``ACTIVITY_SESSIONS`` sessions, with how many there are, when it has run more.

    The domain lists them newest first and caps them at twenty; a current-work revision, the session id and the work items
    of the newest ones sit there. Full detail reads every session.
    """
    agents = data.get("agents")
    if not isinstance(agents, list):
        return data
    bounded, cut = [], False
    for agent in agents:
        sessions = agent.get("sessions") if isinstance(agent, dict) else None
        if isinstance(sessions, list) and len(sessions) > ACTIVITY_SESSIONS:
            cut = True
            agent = {**agent, "session_count": len(sessions), "sessions": sessions[:ACTIVITY_SESSIONS]}
        bounded.append(agent)
    if not cut:
        return {**data, "agents": bounded}
    return {**data, "agents": bounded,
            "sessions_bounded": f"at most the {ACTIVITY_SESSIONS} newest sessions of an agent; session_count says how many "
                                "there are; response_detail=full reads every session"}


# What a conversation read repeats of the call, or says the same of every time.
CONVERSATION_ECHO = ("query", "words", "by", "channels", "order", "nothing_matched", "chat_covered_from")


def _minute(stamp):
    """A stored UTC time to the minute, in a form every time argument takes back."""
    return stamp[:16] + "Z" if isinstance(stamp, str) and stamp.endswith("Z") and len(stamp) > 17 else stamp


def _followed_by(value):
    """What was matched after one item: how the reply begins, the first record change and the first outcomes, with how many
    there were when that is not all; the rest is read with conversation_history_get(id)."""
    view = {}
    if value.get("reply"):
        view["reply"] = value["reply"]["preview"]
    records, outcomes = value.get("records") or [], value.get("outcomes") or []
    if records:
        first, count = records[0], len(records) + value.get("more_records", 0)
        view["first_change"] = {**select(first["record"], ("type", "id", "project_id", "title")), "change": first["change"]}
        if count > 1:
            view["record_count"] = count
    if outcomes:
        count = len(outcomes) + value.get("more_outcomes", 0)
        view["outcomes"] = [{key: _minute(item) if key in ("at", "done_at") else item for key, item in line.items()}
                            for line in outcomes[:FOLLOWED_OUTCOMES]]
        if count > len(view["outcomes"]):
            view["outcome_count"] = count
    if value.get("note"):
        view["note"] = value["note"]
    return view


def _message_row(item):
    """One message as an agent reads it: without what is empty, what most rows share and what its id or another field says."""
    row = {**item, "at": _minute(item["at"])}
    del row["channel"]              # the id begins with it
    if row["by"] == "owner":
        del row["by"]
    if row.get("via") not in ("telegram", "broadcast"):
        row.pop("via", None)
    agent = row.pop("agent", None)
    if agent and agent.get("role") != ORDUBASHY_ROLE:
        row["agent"] = select(agent, ("id", "name"))
    if row.get("source"):
        row["source"] = {key: value for key, value in row["source"].items() if key != "project"}       # project_id names it
    if not row.get("redacted"):
        row.pop("redacted", None)
    if not row.pop("truncated", False) and row.get("chars") == len(row.get("text") or row.get("excerpt") or ""):
        del row["chars"]
    followed = _followed_by(row.pop("followed_by", {}))
    if followed:
        row["followed_by"] = followed
    return row


def _conversation_view(data):
    """The messages in short rows, and of the rest what the call itself does not say."""
    data = {key: _minute(value) if key in ("since", "until") else value
            for key, value in data.items() if key not in CONVERSATION_ECHO}
    if "searched_from" in data:
        del data["since"], data["until"]
        if not data["more"]:
            del data["more"]
    data["items"] = [_message_row(item) for item in data["items"]]
    data["gaps"] = [{key: value for key, value in gap.items() if key != "message"} for gap in data["gaps"]]
    return data


def _fastmail_capability(data):
    """The account, its advertised actions and capabilities, and each folder and identity by the ids the mail operations take."""
    folders = data.get("folders")
    identities = data.get("identities")
    if not isinstance(folders, list) and not isinstance(identities, list):
        return data
    if isinstance(folders, list):
        data["folders"] = [_fastmail_folder(item) if isinstance(item, dict) else item for item in folders]
    if isinstance(identities, list):
        data["identities"] = [select(item, FASTMAIL_IDENTITY_FIELDS) if isinstance(item, dict) else item
                              for item in identities]
    data["not_included"] = ["folder rights, parents and ordering", "identity reply-to and bcc"]
    data["next_read"] = ("fastmail_folders_list or fastmail_identities_list read whole records; "
                         "response_detail=full reads the whole capability view")
    return data


def _fastmail_folder(folder):
    view = select(folder, FASTMAIL_FOLDER_FIELDS)
    for key in FASTMAIL_FOLDER_COUNTS:
        count = folder.get(key)
        if isinstance(count, int) and not isinstance(count, bool):
            view[key] = count
    return view


def _timeline_receipt(data):
    """A filing's receipt: the ids it wrote or skipped, the item's new revision and what now stands as counts."""
    held = data.pop("state", None)
    data.pop("text", None)
    if isinstance(held, dict):
        data["standing"] = {"goal": bool(held.get("goal")), "decisions": len(held.get("decisions") or []),
                            "facts": len(held.get("facts") or []), "progress": bool(held.get("progress")),
                            "questions": len(held.get("questions") or [])}
    data["next_read"] = "timeline_get reads what holds now, with the ids timeline_file removes, answers and drops by"
    return data


def _config_summary(config):
    result = select(config, ("schema_version", "agent_id", "profile_revision", "name", "display_name",
        "status", "runtime", "project_id", "project_revision", "configuration_revision",
        "context_refresh_required", "scope"))
    if isinstance(config.get("role"), dict):
        result["role"] = select(config["role"], ("id", "version"))
    elif config.get("role") is not None:
        result["role"] = config["role"]
    preparation = config.get("preparation")
    if isinstance(preparation, dict):
        drift = preparation.get("projection_drift")
        missing = preparation.get("missing_artifacts")
        result["readiness"] = {
            "ready": preparation.get("ready"),
            "status": preparation.get("status"),
            "refresh_required": bool(config.get("context_refresh_required")),
            "problem": bool(preparation.get("ready") is False
                or config.get("context_refresh_required")
                or (isinstance(drift, list) and drift) or (isinstance(missing, list) and missing)),
        }
    else:
        result["readiness"] = {
            "ready": None, "status": "unknown",
            "refresh_required": bool(config.get("context_refresh_required")),
            "problem": bool(config.get("context_refresh_required")),
        }
    if result["readiness"]["problem"]:
        result["readiness"]["next_read"] = "agent_config_get response_detail=full for preparation diagnostics; response_detail=context without sections for mandatory rules"
    result["not_included"] = ["mandatory instructions", "tool inventory", "skills and paths", "package provenance",
                               "diagnostic preparation report", "work briefing"]
    return result


def _preserved_keys(name, detail):
    preserved = set(ELIDE_PRESERVED_KEYS)
    if name == "inbox_list":
        # An empty subject or a mailbox with no shown messages is still part of the header index.
        preserved.add("mail")
        # The exact input of a one-event detail.
        preserved.add("input")
    if name == "signoffs_get":
        # The explicit null cursor marks the end of a submitted brief; bounded preview `after` values (including None/empty) stay intact.
        preserved.update({"brief_page", "after"})
    if name in {"signoffs_get", "signoffs_list"}:
        # The owner's answer and the frozen form are authored data: an empty note, an empty choice list and an
        # unanswered question are part of the answer, not platform defaults.
        preserved.update({"input", "decision"})
    if name == "signoffs_get" or name in SUBMISSION_WRITES:
        # An empty answer field, or an empty persisted clause list, is meaningful.
        preserved.add("submission")
    # Task custom fields are authored data, but structured signoff previews use
    # a controlled `fields` list whose unchanged entries are intentionally
    # compacted by preview_change(). Keep those rules operation-specific.
    if name in TASK_WRITES or name in {"tasks_get", "tasks_list", "tasks_overview"}:
        preserved.update({"fields", "custom_fields"})
    if name == "tasks_outcome_report":
        # Nulls in the stored item (e.g. clearing next_check_at) and in warnings are part of the write receipt.
        preserved.update({"outcomes", "warning", "warnings", "error", "errors"})
    if name in SIGNOFF_COMPLETION_WRITES:
        preserved.update({"error", "apply_result"})
    if name == "agents_activity_list":
        preserved.update({"items", "item_keys"})
    if detail == "summary" and name == "agents_activity_list":
        preserved.update({"items", "checkpoint_findings", "context", "reference", "scope"})
        preserved.update({"next_cursor", "next_offset", "has_more"})
        preserved.add("project_id")
    if detail == "summary" and name == "agent_config_get":
        preserved.update({"scope", "readiness"})
    return frozenset(preserved)


def present(name, value, detail="compact", *, tool_names=None, sections=None, arguments=None):
    handovers = ()
    if name == "tasks_get" and isinstance(value.get("data"), dict) and "handover_notes" in value["data"]:
        # Only this projection uses the list; every note it leaves in is shown as it is.
        value = {**value, "data": dict(value["data"])}
        handovers = frozenset(value["data"].pop("handover_notes"))
    if detail == "full":
        if name == "signoffs_get" and isinstance(value, dict) and value.get("status") == "ok":
            original = value.get("data")
            if isinstance(original, dict) and isinstance(original.get("signoff"), dict):
                return {**value, "data": {**original, "signoff": signoff_full(original["signoff"])}}
        return value
    if name not in COMPACT_OPERATIONS or value.get("status") != "ok":
        return value
    original = value.get("data")
    if not isinstance(original, dict):
        return value
    def rows(key, fields, transform=None):
        if isinstance(data.get(key), list):
            data[key] = [{**select(item, fields), **(transform(item) if transform else {})}
                         if isinstance(item, dict) else item for item in data[key]]

    def message_view(item):
        return {"message": message_item(item["message"])} if isinstance(item.get("message"), dict) else {}

    def inbox_view(item):
        return {**message_view(item), **inbox_entries(item), **inbox_mail(item),
                **({"reminder": reminder_item(item["reminder"])} if isinstance(item.get("reminder"), dict) else {})}

    def session_views(item):
        if not isinstance(item.get("sessions"), list):
            return {}
        return {"sessions": [select(row, ACTIVITY_SESSION_FIELDS) if isinstance(row, dict) else row
                             for row in item["sessions"]]}

    data = dict(original)
    if detail == "summary":
        if name == "agents_activity_list":
            data = _session_bound(_activity_summary(data))
        elif name == "agent_config_get" and isinstance(data.get("effective_config"), dict):
            data["effective_config"] = _config_summary(data["effective_config"])
            data.pop("work_briefing", None)
        return {**value, "data": elide(data, preserved_keys=_preserved_keys(name, detail)), "response_detail": detail}
    if name in SUBMISSION_WRITES and isinstance(data.get("submission"), dict):
        if isinstance(data["submission"].get("processing"), dict):
            data["submission"] = submission_receipt(name, data["submission"])
        if name == "signoffs_submission_track" and isinstance(data.get("task"), dict):
            data["task"] = select(data["task"], ("id", "project_id", "revision", "status"))
    elif name in SIGNOFF_COMPLETION_WRITES and isinstance(data.get("signoff"), dict):
        data["signoff"] = _signoff_completion(data["signoff"])
    elif name == "signoffs_list":
        # Counted by the state each card is shown with: an approved message that has not gone out is not carried out.
        if "execution_counts" in data:
            data["counts"] = dict.fromkeys(data["counts"], 0)
            for found in data.pop("execution_counts"):
                state = shown_state(found)
                data["counts"][state] = data["counts"].get(state, 0) + found["n"]
        # The alert as the flags a list decides by, rather than its stored record.
        rows("items", SIGNOFF_INDEX_FIELDS,
             lambda item: {"state": shown_state(item), **({"attention": signoff_attention(item["attention"])}
                                                         if isinstance(item.get("attention"), dict) else {})})
    elif name == "signoffs_get" and isinstance(data.get("signoff"), dict):
        data["signoff"] = signoff_detail(data["signoff"])
        submission = data.get("submission")
        if isinstance(submission, dict) and isinstance(submission.get("proposal"), dict):
            proposal = dict(submission["proposal"])
            if proposal.pop("preview_json", None) is not None:
                proposal["read"] = "response_detail=full for the frozen proposal"
            data["submission"] = {**submission, "proposal": proposal}
    elif name == "inbox_list" and "input" in data:
        data["asks"] = [{**ask, "text": ask["text"][:INBOX_ASK_TEXT], "text_cut": True}
                        if len(ask["text"]) > INBOX_ASK_TEXT else ask for ask in data["asks"]]
    elif name == "inbox_list":
        rows("items", INBOX_EVENT_FIELDS, inbox_view)
    elif name == "agents_messages_list" and isinstance(data.get("items"), list):
        data["items"] = [message_item(item) if isinstance(item, dict) else item for item in data["items"]]
    elif name == "agents_activity_list":
        rows("agents", ACTIVITY_AGENT_FIELDS, session_views)
        data = _session_bound(data)
    elif name == "conversation_history_search" and isinstance(data.get("items"), list):
        data = _conversation_view(data)
    elif name == "fastmail_capabilities_get":
        data = _fastmail_capability(data)
    elif name in {"timeline_file", "timeline_file_answer"} and isinstance(data.get("filed"), dict):
        data = _timeline_receipt(data)
    elif name in {"agents_message_recipients"}:
        rows("items", RECIPIENT_FIELDS)
    elif name == "tables_rows_list" and isinstance(data.get("items"), list):
        rows("items", TABLE_ROW_FIELDS)
        if len(data["items"]) > TABLE_WHOLE_ROWS:
            data["items"], cut = table_cells(data["items"])
            if cut:
                data["cells_cut"] = {"count": cut, "read": "equals or query for one row, or response_detail=full"}
    elif name == "tables_list" and isinstance(data.get("items"), list):
        data["items"] = [table_row(item) for item in data["items"]]
        data["read"] = "tables_get returns one whole"
    elif name == "schedules_list" and isinstance(data.get("schedules"), list):
        data["schedules"] = [schedule_row(item) for item in data["schedules"]]
        data["read"] = "schedules_get returns one whole"
    elif name == "schedules_get" and isinstance(data.get("recent_firings"), list):
        data["recent_firings"] = schedule_firings(data["recent_firings"])
    elif name == "sessions_list" and isinstance(data.get("sessions"), list):
        data["sessions"] = [session_row(item) for item in data["sessions"]]
    elif name == "sessions_get" and isinstance(data.get("session"), dict):
        data["session"] = session_detail(data["session"])
    elif name == "tasks_get" and isinstance(data.get("task"), dict):
        data["task"] = task_decision(data["task"], arguments or {}, handovers)
    elif name in {"tasks_notes_list", "tasks_thread_get"} and isinstance(data.get("notes"), list):
        entry = thread_entry if name == "tasks_thread_get" else task_note
        data["notes"] = [entry(note) if isinstance(note, dict) else note for note in data["notes"]]
    elif name == "tasks_overview" and data.get("view") == "holders" and isinstance(data.get("holders"), list):
        data = bounded_holders(data)
    elif name == "work_review_get":
        data = bounded_review(data)
    elif name == "operations_describe" and isinstance(data.get("tools"), list):
        # A multi-tool probe answers availability/permission; the exact schema
        # comes from a single-name call or full detail.
        if len(data["tools"]) > 1:
            data["tools"] = [{key: item for key, item in tool.items() if key != "input_schema"}
                             if isinstance(tool, dict) else tool for tool in data["tools"]]
    elif name in TASK_WRITES and isinstance(data.get("task"), dict):
        data["task"] = task_receipt(name, data["task"], arguments)
        if data["task"] is not original["task"]:       # a receipt; a whole Task keeps the list beside its notes
            drop_handover_index(data)
    elif name == "tasks_list" and isinstance(data.get("tasks"), list):
        data["tasks"] = [task_index(task) if isinstance(task, dict) else task for task in data["tasks"]]
    elif name == "inbox_resolve":
        rows("saved", ("clause", "kind", "id"))
    elif name == "agents_message_send" and isinstance(data.get("message"), dict):
        data["message"] = select(data["message"], MESSAGE_RECEIPT_FIELDS)
    elif name == "signoffs_input_create" and isinstance(data.get("signoff"), dict):
        data["signoff"] = select(data["signoff"], SIGNOFF_FIELDS)
    elif name == "tables_rows_write" and isinstance(data.get("rows"), list):
        data["rows"] = [select(row, ("id", "table_id", "revision", "created_by", "updated_by")) for row in data["rows"]]
        if isinstance(data.get("table"), dict):
            data["table"] = select(data["table"], ("id", "revision", "title", "archived"))
    elif name == "agent_config_get" and isinstance(data.get("effective_config"), dict):
        config = data["effective_config"]
        # effective_config_id always equals configuration_revision; one spelling.
        summary = select(config, ("schema_version", "agent_id", "profile_revision", "name", "display_name",
            "status", "runtime", "role", "scope", "assignment_brief", "workspace", "project_id",
            "project_revision", "configuration_revision", "context_refresh_required", "plugins"))
        tools = config.get("tools", [])
        summary["tool_counts"] = dict(Counter(tool["effective_mode"] for tool in tools))
        summary["tool_inventory_omitted"] = True
        if tool_names is not None:
            requested, matched = set(tool_names), set()
            selected = []
            for tool in tools:
                found = requested & {tool["canonical_operation"], *tool.get("exposed_aliases", [])}
                if found:
                    matched.update(found)
                    selected.append(select(tool, ("canonical_operation", "exposed_aliases", "effective_mode", "available", "denial_reason")))
            summary["tools"] = selected
            summary["unknown_tools"] = [item for item in tool_names if item not in matched]
        if detail == "context":
            # The rendered bundle contains authoritative source/revision/hash headers.
            # Do not repeat the separate entries or replace mandatory text with a summary.
            # An explicit sections selection keeps the named rules verbatim and
            # names every omitted section with its own hash.
            summary["mandatory_context"] = (sectioned_context(config["mandatory_context"], sections)
                if sections is not None
                else select(config["mandatory_context"], ("rendered", "bundle_hash", "character_count")))
        summary["skills"] = [select(skill, ("name", "description", "generated_path")) for skill in config.get("skills", [])]
        preparation = config.get("preparation", {})
        summary["preparation"] = select(preparation, ("ready", "status", "projection_drift", "missing_artifacts"))
        summary["preparation"]["runtimes"] = {runtime: select(report, ("ready", "projection_drift"))
            for runtime, report in preparation.get("runtimes", {}).items()}
        data["effective_config"] = summary
        data.pop("work_briefing", None)
    return {**value, "data": elide(data, preserved_keys=_preserved_keys(name, detail)), "response_detail": detail}
