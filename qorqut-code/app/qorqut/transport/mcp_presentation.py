"""Shapes results for agents after the operation ran; nothing here changes what was stored or what a write prepared."""

from collections import Counter
import copy
from functools import partial
import hashlib
from itertools import accumulate, takewhile
import json
import re

from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut.signoffs.execution import shown_state
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.contracts import DomainError
import yaml

TASK_WRITES = frozenset({"tasks_create", "tasks_update", "tasks_assign", "tasks_complete", "tasks_comment",
                         "tasks_outcome_report"})
SUBMISSION_WRITES = frozenset(f"signoffs_submission_{step}" for step in ("claim", "resolve", "handle", "block", "track"))
SIGNOFF_COMPLETION_WRITES = frozenset({"signoffs_reject", "signoffs_input_cancel", "signoffs_input_answer_delegated"})
INDEX_READS = frozenset("""signoffs_list signoffs_get inbox_list agents_activity_list agents_messages_list
    agents_message_recipients tables_rows_list tasks_get tasks_notes_list tasks_thread_get operations_describe
    schedules_list schedules_get sessions_list sessions_get tasks_overview assignees_list tables_list""".split())
COMPACT_OPERATIONS = TASK_WRITES | SUBMISSION_WRITES | SIGNOFF_COMPLETION_WRITES | INDEX_READS | frozenset(
    """agents_message_send signoffs_input_create inbox_resolve fastmail_capabilities_get conversation_history_search
    timeline_file timeline_file_answer tasks_list work_review_get tables_rows_write agent_config_get""".split())

RESULT_CHARACTER_BUDGET = 40_000  # with room to spare below the size at which a harness refuses a tool result
RESULT_NOTICE_ROOM = 2_500
INBOX_ENTRY_LIMIT, INBOX_ENTRY_TEXT, INBOX_ASK_TEXT = 3, 300, 200
MESSAGE_TEXT_LIMIT, REMINDER_VALUE_LIMIT = 300, 200
SIGNOFF_CHANGES, SIGNOFF_CHANGE_FIELDS, SIGNOFF_FIELD_VALUE, SIGNOFF_EXPLANATION = 5, 8, 300, 1500
TASK_RECEIPT_TEXT_LIMIT, TASK_RECEIPT_CHILD_LIMIT, TASK_NEXT_STEP_LIMIT = 200, 10, 120
TASK_CHILD_PREVIEW, TASK_NOTE_PREVIEW, HOLDER_TASK_PREVIEW, WORK_REVIEW_PREVIEW = 5, 3, 5, 3
ACTIVITY_SESSIONS, FOLLOWED_OUTCOMES = 3, 3
# A table read of more rows than this is looked through: its long cells show their start.
TABLE_WHOLE_ROWS, TABLE_CELL_TEXT = 10, 120
# How much of a long text a list row shows.
ROW_TEXT = 200
# Byte payloads that an agent reassembles: never measured, cut or renamed.
BOUND_PROTECTED_KEYS = frozenset({"content_base64", "_mcp_images"})


def _detail_schema(choices, text):
    return {"enum": choices.split(), "default": "compact", "description": instruction_text("mcp-presentation-" + text)}


DETAIL_SCHEMA = _detail_schema("compact full text", "compact-receipt-index-by-default-platform-defaults")
DETAIL_SCHEMAS = {
    "agents_activity_list": _detail_schema("compact summary full text", "compact-by-default-summary-is-a-bounded"),
    "agent_config_get": _detail_schema("compact summary context full", "identity-scope-by-default-summary-is-readiness")}
SELECTION_SCHEMAS = {
    "tool_names": {
        "type": "array", "minItems": 1, "maxItems": 20, "uniqueItems": True,
        "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 100},
        "description": instruction_text("mcp-presentation-optional-exact-operation-names-aliases-whose-current")},
    "sections": {
        "type": "array", "minItems": 1, "maxItems": 20, "uniqueItems": True,
        "items": {"type": "string", "minLength": 1, "maxLength": 120},
        "description": instruction_text("mcp-presentation-context-only-return-exactly-these-sections-of")}}


def detail_schema(name):
    return DETAIL_SCHEMAS.get(name, DETAIL_SCHEMA)


def _refuse(message):
    raise DomainError("validation_error", message)


def split_detail(name, arguments):
    if not isinstance(arguments, dict):
        _refuse("Operation arguments must be an object")
    arguments = dict(arguments)
    if "response_detail" not in arguments:
        return arguments, "compact"
    if name not in COMPACT_OPERATIONS:
        _refuse("response_detail is not supported by this operation")
    detail, choices = arguments.pop("response_detail"), detail_schema(name)["enum"]
    if detail not in choices:
        _refuse("response_detail must be " + ", ".join(choices))
    return arguments, detail


def _split_names(key, details, pattern, message, name, arguments, detail):
    arguments = dict(arguments)
    if key not in arguments:
        return arguments, None
    names = arguments.pop(key)
    if (name != "agent_config_get" or detail not in details or not isinstance(names, list) or not 1 <= len(names) <= 20
            or not all(isinstance(item, str) and re.fullmatch(pattern, item) for item in names)
            or len(set(names)) < len(names)):
        _refuse(message)
    return arguments, names


def split_tool_names(name, arguments, detail):
    return _split_names("tool_names", ("compact", "context"), r"[a-z][a-z0-9_]{0,99}",
                        "tool_names requires 1–20 unique operation names on compact/context agent_config_get",
                        name, arguments, detail)


def split_sections(name, arguments, detail):
    return _split_names("sections", ("context",), r"(?s:.{1,120})",
                        "sections requires 1-20 unique section titles on context agent_config_get", name, arguments, detail)


def split_selections(name, arguments, detail):
    arguments, tool_names = split_tool_names(name, arguments, detail)
    arguments, sections = split_sections(name, arguments, detail)
    return arguments, {"tool_names": tool_names, "sections": sections}


_INDEX_TEXT = "compact-index-omitted-fields-are-empty-or"
_DESCRIPTIONS = {
    **dict.fromkeys(INDEX_READS, _INDEX_TEXT),
    **dict.fromkeys(TASK_WRITES | {"tasks_list"}, "returns-a-compact-task-index-receipt-tasks"),
    **dict.fromkeys(SIGNOFF_COMPLETION_WRITES | SUBMISSION_WRITES, "returns-a-short-decision-execution-receipt-approval"),
    "tables_rows_write": "returns-row-ids-revisions-not-echoed-cells",
    "agent_config_get": "compact-identity-scope-by-default-response-detail",
    "signoffs_list": "compact-status-attention-index-signoffs-get-reads",
    "signoffs_get": "decision-bindings-and-approval-evidence-are-complete",
    "agents_message_send": "returns-a-delivery-receipt-message-thread-event",
    "signoffs_input_create": "returns-the-created-signoff-s-status-index",
    "agents_activity_list": "compact-index-by-default-response-detail-summary",
    "tasks_get": "decision-view-of-one-task-identity-revision",
    "tasks_overview": "holder-index-each-holder-s-counts-and-first",
    "work_review_get": "work-review-compact-newest-items-and-counts",
    "operations_describe": "multiple-names-return-availability-mode-description-name"}


_PLAIN_DESCRIPTIONS = {
    "schedules_list": " Short rows, texts cut to their start. A reminder is named by its text; its id is also its "
                      "reminder_id. schedules_get returns one schedule whole.",
    "schedules_get": " Older firings give only the id and state of their session; response_detail=full returns its last "
                     "update too.",
    "sessions_get": " Older updates give only kind, time and output; response_detail=full returns their text.",
    "tables_list": " Columns are {id: name}; tables_get returns their types and the rest.",
    "tables_rows_list": f" With more than {TABLE_WHOLE_ROWS} rows, text cells are cut to {TABLE_CELL_TEXT} characters; ask "
                        "for columns, narrow with equals or query, or use response_detail=full to read them whole."}


def description(name):
    if name in _PLAIN_DESCRIPTIONS:
        return _PLAIN_DESCRIPTIONS[name]
    text = instruction_text("mcp-presentation-" + _DESCRIPTIONS[name]) if name in _DESCRIPTIONS else ""
    if name == "inbox_list":
        text += (" has_owner_note flags an acknowledgment that needs a note reference; its absence does not rule out owner text."
                 " An event already shown in this conversation and unchanged comes back as one line; read it with event_id for "
                 "the full entry.")
    return text


def select(value, keys):
    return {key: value[key] for key in keys if key in value}


def typed(value, key, kind):
    """``value[key]`` when it is a ``kind``, else an empty one."""
    item = value.get(key)
    return item if isinstance(item, kind) else kind()


def _held(value, *keys):
    """The ``keys`` whose value is not empty, false or null."""
    return {key: value[key] for key in keys if value.get(key)}


def _pick(fields):
    return partial(select, keys=fields.split())


def _each(rows, project):
    return [project(row) if isinstance(row, dict) else row for row in rows]


def _each_at(data, key, project):
    """In place, like ``_one_at``."""
    if isinstance(data.get(key), list):
        data[key] = _each(data[key], project)


def _one_at(data, key, project):
    if isinstance(data.get(key), dict):
        data[key] = project(data[key])


def _in_full(**facts):
    return {**facts, "read": "response_detail=full"}


def bounded_text(value, limit):
    """``(text, cut)``: ``value`` cut to at most ``limit`` characters with a visible mark when it had to be shortened."""
    if not isinstance(value, str) or len(value) <= limit:
        return value, False
    return value[:limit - 1] + "…", True


def row_text(value):
    return bounded_text(value, ROW_TEXT)[0]


def _cut_text(value, key, limit):
    """In place."""
    text = value.get(key)
    if isinstance(text, str) and len(text) > limit:
        value[key], value[f"{key}_cut"] = text[:limit], _in_full(characters=len(text))
    return value


def _first(rows, limit):
    return [*rows[:limit], f"+{len(rows) - limit} more"] if len(rows) > limit else rows


# Tasks

_task_outcome = _pick("id revision description evidence_key evidence_requirement next_actor_id next_actor_name next_check_at "
                      "state blocker")
_task_decision_fields = _pick(
    "id project_id project_name revision title status work_status kind created_by created_by_name input_needed "
    "input_requests input_version input_request_missing due snoozed snoozed_until assignee_ids assignees worker_ids workers "
    "blocked_by blockers unresolved_blockers parent_id parent status_line next_step note_count")
_task_index_fields = _pick(
    "id project_id project_name revision title status work_status kind assignees workers blocked_by unresolved_blockers due "
    "snoozed snoozed_until next_step match more_entries")
_person = _pick("id kind name display_name ended")
_note_fields = _pick("id body created_by_name author_id recorder_id recorder_name created_at")
# What the caller of an outcome report just sent, and what the outcome already said before it.
TASK_REPORT_KNOWN = frozenset("""task_id description source_ref evidence_key evidence_requirement next_actor_name created_at
    created_by updated_at evidence_recorded_by last_event_id""".split())
# A handover note that goes on from the one before it says so where its text starts, on any of its lines.
HANDOVER_GOES_ON = re.compile(r"^Handoff: (?:[^\n]*? is \w+\. )?(?:unchanged|same as|no change)\b", re.I | re.M)
# A write's argument and the record key that shows it as stored.
TASK_WRITE_FIELDS = tuple({
    **{field: field for field in """title task_type record_type kind status due snoozed_until next_step overview status_line
       tags fields archived customer_kind customer_state customer_profile email_conversation_id""".split()},
    "parent_id": "parent", "assignee_ids": "assignees", "worker_ids": "workers", "blocked_by": "blockers"}.items())


def _name_people(view, project=_person):
    for key in ("assignees", "workers"):
        _each_at(view, key, project)


def _task_person(value):
    person = _person(value)
    if str(person.get("name")).casefold() == str(person.get("display_name")).casefold():
        person.pop("name", None)
    return person


def _task_note(value):
    """The recorder only where it is not the author, the attribution only where it says more than the note itself."""
    note = _note_fields(value)
    if (note.get("recorder_id"), note.get("recorder_name")) == (note.get("author_id"), note.get("created_by_name")):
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


def _thread_entry(value):
    """A note, or what the system recorded, with the change it recorded."""
    entry = _task_note(value)
    if value.get("kind") == "system":
        entry.update(select(value, ("kind", "change")))
    if value.get("summary"):
        entry["summary"] = value["summary"]
    return entry


def _current_notes(notes, handovers):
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


def _owner_words(note):
    return (note.get("author_kind") == "human" or note.get("is_owner") is True
            or typed(note, "attribution", dict).get("kind") in ("explicit_owner_statement", "owner_intent"))


def _more_children(task):
    return {"children_has_more": True} if task.get("children_has_more") else {}


def _said_once(task):
    """In place: drops what another field of the same Task says. People are named once, in ``workers`` or ``assignees``;
    elsewhere their id stands for them."""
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


def _task_decision(task, arguments, handovers):
    view = _task_decision_fields(task)
    _name_people(view, _task_person)
    children, notes = typed(task, "children", list), task.get("notes")
    if children:
        view.update(children=children[:TASK_CHILD_PREVIEW], children_count=len(children), **_more_children(task))
        if len(children) > TASK_CHILD_PREVIEW:
            view["children_omitted"] = len(children) - TASK_CHILD_PREVIEW
        if task.get("children_has_more") or len(children) > TASK_CHILD_PREVIEW:
            view["children_read"] = "tasks_list(parent_id=<this Task's id>, include_closed=true) lists every child"
    include_settled = arguments.get("include_settled_outcomes") is True
    outcomes = [_task_outcome(row) for row in task.get("outcomes") or ()
                if isinstance(row, dict) and (include_settled or row.get("state") in ("open", "blocked"))]
    if outcomes:
        view["outcomes"] = outcomes
    if task.get("outcomes_settled"):
        view["outcomes_settled"] = task["outcomes_settled"]["count"]
    if isinstance(notes, list):
        # A Task read returns its notes newest first. Handover notes and the owner's words stay however old they are.
        current, older = _current_notes(notes, handovers)
        shown = [note for index, note in enumerate(current) if index < TASK_NOTE_PREVIEW
                 or isinstance(note, dict) and (note.get("id") in handovers or _owner_words(note))]
        view["notes"] = _each(shown, _task_note)
        if older:
            view["older_handover_notes"] = older
        if len(shown) < len(current):
            view["notes_omitted"] = len(current) - len(shown)
        if len(shown) < len(notes):
            view["notes_omitted_read"] = "response_detail=full returns them; tasks_notes_list pages older notes"
    # ``associated`` is there only when the call asked for it, and a cursor only when it pages through the notes here.
    for key in (("notes_next_cursor",) if arguments.get("notes_cursor") else ()) + ("notes_hidden", "associated"):
        if task.get(key) is not None:
            view[key] = task[key]
    return _said_once(view)


def _task_row(task):
    row = _task_index_fields(task)
    _name_people(row)
    if "next_step" in row:
        row["next_step"], cut = bounded_text(row["next_step"], TASK_NEXT_STEP_LIMIT)
        if cut:
            row["next_step_truncated"] = True
    return row


def _stored_value(value):
    if isinstance(value, str) and len(value) > TASK_RECEIPT_TEXT_LIMIT:
        return _in_full(characters=len(value))
    if isinstance(value, (list, tuple, dict)) and len(value) > 20:
        return _in_full(**{"omitted_keys" if isinstance(value, dict) else "omitted_entries": len(value)})
    return value


def _outcome_receipt(task, arguments, receipt):
    """The whole Task when the reported outcome cannot be told."""
    outcomes, identity = typed(task, "outcomes", list), arguments.get("outcome_id")
    whole = all(isinstance(row, dict) and {"id", "revision", "state"} <= row.keys() for row in outcomes)
    changed = next((row for row in outcomes if row["id"] == identity), None) if whole and identity and task.get("id") else None
    if changed is None:
        return task
    diagnostics = ("warning", "warnings", "error", "errors")
    siblings = [select(row, ("id", "revision", "state", *diagnostics)) for row in outcomes if row is not changed]
    sent = {"evidence_reference": arguments.get("reference"), "evidence_label": arguments.get("label")}
    reported = {key: item for key, item in changed.items()
                if key not in TASK_REPORT_KNOWN and (key not in sent or item != sent[key])}
    return {**receipt, **select(task, ("title", "project_id", "blocked_by", "blockers", *diagnostics)),
            "outcomes": [reported, *siblings]}


def task_receipt(name, task, arguments):
    """One Task write's receipt, built from the returned record and the call's own arguments."""
    arguments = arguments if isinstance(arguments, dict) else {}
    changes = typed(arguments, "changes", dict)
    written = set(arguments if name == "tasks_create" else changes)
    if name == "tasks_assign":
        written.add("assignee_ids")
    elif name == "tasks_complete":
        written.update(("status", "status_line") if "result" in arguments else ("status",))
    receipt = {**select(task, ("id", "revision", "status")), "work_status": task.get("work_status") or task.get("status"),
               **_held(task, "due", "snoozed_until", "snoozed", "unresolved_blockers", "input_requests", "input_needed",
                       "input_request_missing", "archived")}
    if task.get("input_requests"):
        receipt.update(select(task, ("input_version",)))
    receipt.update((field, _stored_value(task.get(field))) for argument, field in TASK_WRITE_FIELDS if argument in written)
    if isinstance(changes.get("related_task"), dict):
        receipt["related_task"] = select(changes["related_task"], ("task_id", "project_id", "linked"))
    if name == "tasks_create":
        receipt.update(select(task, ("title", "project_id", "project_name")))
    if name in ("tasks_create", "tasks_assign"):
        receipt["assignees"] = task.get("assignees") or []
    if name == "tasks_create":
        receipt.update(_held(task, "workers"))
    if name == "tasks_outcome_report":
        receipt = _outcome_receipt(task, arguments, receipt)
        if receipt is task:
            return task
    newest = next(iter(typed(task, "notes", list)), None)
    if isinstance(newest, dict) and not arguments.keys().isdisjoint(("note", "text", "result", "relay", "summary")):
        # The newest note is the one this write left.
        receipt.update(note=select(newest, ("id", "created_at")), **select(task, ("note_count",)))
    if name == "tasks_complete" and arguments.get("children") == "close":
        children = [select(child, ("id", "title", "status")) for child in task.get("children") or () if isinstance(child, dict)]
        if children:
            receipt["children"] = children[:TASK_RECEIPT_CHILD_LIMIT]
            if len(children) > TASK_RECEIPT_CHILD_LIMIT:
                receipt["children_more"] = len(children) - TASK_RECEIPT_CHILD_LIMIT
            receipt.update(_more_children(task))
    return receipt


def drop_handover_index(data):
    """``data`` of a Task write's receipt without ``handover_notes``, by which a read picks among older notes: a receipt
    shows none. The list stays where it names the note this call wrote, which says that it is a handover note."""
    note = data["task"].get("note")
    if not (isinstance(note, dict) and note.get("id") in data.get("handover_notes", ())):
        data.pop("handover_notes", None)


def _bounded_holders(data):
    omitted = 0

    def first_tasks(group):
        nonlocal omitted
        tasks = typed(group, "tasks", list)
        further = len(tasks) - HOLDER_TASK_PREVIEW
        if further <= 0:
            return group
        omitted += further
        return {**group, "tasks": tasks[:HOLDER_TASK_PREVIEW], "tasks_not_shown": further}

    data["holders"] = _each(data["holders"], first_tasks)
    if omitted:
        data["holders_bounded"] = {
            "tasks_per_holder": HOLDER_TASK_PREVIEW, "tasks_not_shown": omitted,
            "read": 'response_detail="full" shows the rest of this page; next_cursor continues to the next page'}


def _newest_items(section):
    """The newest rows come last."""
    result, items = dict(section), typed(section, "items", list)
    omitted = max(0, len(items) - WORK_REVIEW_PREVIEW)
    if omitted:
        result.update(items=items[-WORK_REVIEW_PREVIEW:], items_omitted=omitted)
    for key, value in section.items():
        if isinstance(value, dict):
            result[key], nested = _newest_items(value)
            omitted += nested
    return result, omitted


def _bounded_review(data):
    bounded, omitted = _newest_items({key: value for key, value in data.items() if key != "carried_out"})
    data = {key: bounded.get(key, value) for key, value in data.items()}
    if omitted:
        data["items_bounded"] = {
            "items_per_list": WORK_REVIEW_PREVIEW, "items_omitted": omitted,
            "read": 'response_detail="full" returns every item this read returned; a larger limit reads older ones'}
    return data


# Schedules, sessions and tables

_schedule_fields = _pick("id revision name kind when status paused_reason next_at project_id")
_reminder_state_fields = _pick("recipient_id state occurrence_id time_critical notification_delivery")
_table_fields = _pick("id project_id title description table_kind revision row_count archived updated_at")


def _schedule_row(value):
    """One schedule of a list: what it is, when it runs next, its state and the ids its tools take."""
    row = _schedule_fields(value)
    action, reminder = value.get("action"), value.get("reminder")
    if isinstance(reminder, dict):
        # A reminder is named by the start of its text, and its schedule's id is its reminder id.
        row["name"] = row_text(reminder.get("text"))
        row["reminder"] = {key: item for key, item in _reminder_state_fields(reminder).items() if item}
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
        row["routine"] = select(value["routine"], ("program", "why", "available", "unavailable_reason"))
    if isinstance(value.get("approval"), dict):
        row["approval"] = select(value["approval"], ("signoff_id",))
    return row


def _schedule_firings(firings):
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


def _session_row(value):
    """One session of its manager's list, without the manager's own id, and with the time it started only where that is not
    the minute it was created."""
    at_once = str(value.get("started_at"))[:16] == str(value.get("created_at"))[:16]
    return {key: item for key, item in value.items() if key != "manager_id" and not (key == "started_at" and at_once)}


def _session_detail(value):
    """One session: its record, its brief and its newest update whole, the older updates as kind and time with what they
    delivered."""
    session = _session_row(value)
    updates = session.get("updates")
    if isinstance(updates, list) and updates:
        session.pop("last_update", None)            # the newest update
        session["updates"] = [{key: item for key, item in updates[0].items() if key != "session_id"}] + [
            select(update, ("kind", "created_at", "output")) for update in updates[1:]]
        if len(updates) > 1:
            session["updates_read"] = "response_detail=full returns the text of the older ones"
    return session


def _table_summary(value):
    """One table of a list, its columns as ``{id: name}``."""
    row = _table_fields(value)
    if isinstance(value.get("columns"), list):
        row["columns"] = {column["id"]: column["name"] for column in value["columns"]}
    return row


def _table_cells(rows):
    """``(rows, count)``: the rows with every long text cell cut to its start, and how many cells that were."""
    count, shown = 0, []
    for row in rows:
        if isinstance(row.get("cells"), dict):
            cells = {key: bounded_text(item, TABLE_CELL_TEXT) for key, item in row["cells"].items()}
            count += sum(cut for _, cut in cells.values())
            row = {**row, "cells": {key: item for key, (item, _) in cells.items()}}
        shown.append(row)
    return shown, count


# Inbox and messages

INBOX_EVENT_FIELDS = tuple(
    "id source_type source_id event_type summary created_at project_id actor_name message source entries entries_more "
    "submission_id submission_status has_owner_note outcome_decision linked_tasks kind status source_version schema_version "
    "owner_note wake unattended_tasks unattended_tasks_more".split())
_event_fields = partial(select, keys=INBOX_EVENT_FIELDS)
_message_fields = _pick(
    "id event_id thread_id reply_to sender_id sender_name recipient_id recipient_name current_sender_id current_sender_name "
    "current_recipient_id current_recipient_name counterpart_id body summary created_at acknowledged_at outcome author_id "
    "recorder_id recorder_name attribution is_owner")


def _message(value):
    """The owner's own body is an instruction and is never shortened."""
    item = _message_fields(value)
    for side in ("sender", "recipient"):
        if item.get(f"current_{side}_id") == item.get(f"{side}_id"):
            item.pop(f"current_{side}_id", None)
            item.pop(f"current_{side}_name", None)
    if not value.get("is_owner"):
        _cut_text(item, "body", MESSAGE_TEXT_LIMIT)
    return _cut_text(item, "outcome", MESSAGE_TEXT_LIMIT)


def _entry(entry):
    text = entry.get("text")
    if isinstance(text, str) and len(text) > INBOX_ENTRY_TEXT:
        return {**entry, "text": text[:INBOX_ENTRY_TEXT], "truncated": True}
    return entry


def _reminder(value):
    def bounded(source, fields):
        return {key: item[:REMINDER_VALUE_LIMIT] if isinstance(item, str) else item
                for key, item in select(source, fields).items()}

    pointer = bounded(value, ("reminder_id", "occurrence_id", "due_at", "time_critical", "project_id"))
    if isinstance(value.get("linked_item"), dict):
        pointer["linked_item"] = bounded(value["linked_item"], ("type", "id", "project_id"))
    return pointer


def _is_mail_arrival(event):
    return event.get("source_type") == "mail_arrivals" and event.get("event_type") == "new_mail"


def _count_headers(mail):
    """In place; compaction and the size limit both take headers away."""
    mail["shown"] = sum(len(box["messages"]) for box in mail["mailboxes"])
    if isinstance(mail.get("count"), int):
        mail["more"] = max(0, mail["count"] - mail["shown"])


def _inbox_event(event):
    item, entries, mail = _event_fields(event), event.get("entries"), event.get("mail")
    _one_at(item, "message", _message)
    if isinstance(entries, list):
        item["entries"] = _each(entries[-INBOX_ENTRY_LIMIT:], _entry)
        further = len(entries) + typed(event, "entries_more", int) - len(item["entries"])
        if further:
            item["entries_more"] = further
            read = {"tasks": "tasks_get", "signoffs": "signoffs_notes_list"}.get(event.get("source_type"))
            if read:
                item["entries_read"] = read
    if _is_mail_arrival(event) and isinstance(mail, dict) and isinstance(mail.get("mailboxes"), list):
        item["mail"] = {**select(mail, ("count",)), "mailboxes": [
            {**select(box, ("address", "count")), "messages": [
                select(message, ("sender", "subject")) for message in box["messages"] if isinstance(message, dict)]}
            for box in mail["mailboxes"] if isinstance(box, dict) and isinstance(box.get("messages"), list)]}
        _count_headers(item["mail"])
    if isinstance(event.get("reminder"), dict):
        item["reminder"] = _reminder(event["reminder"])
    return item


# Signoffs

_choice = _pick("id label")
_signoff_index = _pick(
    "id review_scope proposal_revision status_revision state decision_state actionable execution_state held_until category "
    "input_kind operation_name title report_task proposer_agent_id proposer_display_name initiated_by_display_name attention "
    "job_id outcome created_at updated_at supersedes_id superseded_by_id")


def _attention(value):
    """What ``signoffs_attention_set`` takes back, which must be complete."""
    return {**select(value, ("notify", "urgent", "blocking")),
            **{key: value[key] for key in ("reason", "deadline", "snoozed_until") if value.get(key) not in (None, "", False)}}


def _signoff_row(signoff):
    row = {**_signoff_index(signoff), "state": shown_state(signoff)}
    _one_at(row, "attention", _attention)
    return row


def _bounded_field(key, value):
    if isinstance(value, (list, dict)):
        size = len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))
        return {key: value if size <= SIGNOFF_FIELD_VALUE else _in_full(characters=size)}
    return _cut_text({key: value}, key, SIGNOFF_FIELD_VALUE)


def _change_line(change):
    kind, fields, diff = change.get("kind"), change.get("fields"), change.get("diff")
    line = {**select(typed(change, "resource", dict), ("label", "resource_type", "resource_id")), **select(change, ("kind",))}
    unchanged = kind == "text" and diff is not None and change.get("before") == change.get("after")
    if not unchanged and isinstance(fields, list):
        line["fields"] = _first([
            {"path": field.get("path"), **_bounded_field("after", field.get("after"))} for field in fields
            if isinstance(field, dict) and (kind != "structured" or field.get("before") != field.get("after"))],
            SIGNOFF_CHANGE_FIELDS)
    elif not unchanged and isinstance(diff, str):
        line["changed_lines"] = sum(row[:1] in "+-" and not row.startswith(("+++", "---")) for row in diff.splitlines())
    if unchanged or change.get("unchanged"):
        line["unchanged"] = True
    return {key: item for key, item in line.items() if item not in (None, "", [])}


def _preview(value):
    """Without ``changes`` it only repeats the form, so nothing is kept."""
    changes, effects = value.get("changes"), typed(value, "effects", list)
    if not isinstance(changes, list):
        return {}
    return {"change_count": len(changes), "changes": _each(changes[:SIGNOFF_CHANGES], _change_line),
            "read": "response_detail=full for the whole preview", **_held(value, "not_before"),
            **({"effects": _first(effects, SIGNOFF_CHANGES)} if effects else {})}


def _form(value, brief):
    if brief:
        # The explanation is the submitted document itself; only the size limit may cut it, and names how to read on.
        kept = select(value, ("kind", "title", "explanation"))
    else:
        kept = {key: value[key] for key in ("kind", "audience", "title", "explanation", "tab") if value.get(key) not in (None, "")}
        if typed(value, "choices", list):
            kept["choices"] = _each(value["choices"], _choice)
        if isinstance(value.get("questions"), list):
            questions = [{"id": question.get("id"), "prompt": question.get("prompt"),
                          "choices": _each(question.get("choices") or [], _choice)}
                         for question in value["questions"] if isinstance(question, dict)]
            kept["questions"] = [{key: item for key, item in question.items() if item not in (None, "")} for question in questions]
        if isinstance(value.get("draft_fields"), list):
            kept["draft_fields"] = _each(value["draft_fields"], lambda field: {
                **_choice(field), **(_bounded_field("value", field["value"]) if "value" in field else {})})
        _cut_text(kept, "explanation", SIGNOFF_EXPLANATION)
    return {**kept, "read": "response_detail=full for the submitted form"}


def _signoff_detail(value):
    hidden = {"updated_sequence", "operation_version", "expected_targets", "proposer_principal_id",
              "initiated_by_principal_id", "review_project_id"}
    if value.get("affected_scope") == value.get("review_scope"):
        hidden.add("affected_scope")
    if isinstance(value.get("execution"), dict) and "error" not in value["execution"]:
        hidden.add("execution")
    if not isinstance(value.get("input"), dict):
        hidden.add("input")
    result = {key: item for key, item in {**value, "state": shown_state(value)}.items() if key not in hidden}
    _one_at(result, "attention", _attention)
    _one_at(result, "preview", _preview)
    _one_at(result, "input", partial(_form, brief=value.get("operation_name") == "brief_submit"))
    history = typed(value, "draft_history", dict)
    if isinstance(history.get("items"), list):
        result["draft_history"] = {
            "count": len(history["items"]), **_held(history, "next_before"),
            "read": "response_detail=full for the saved versions"}
    return result


def _signoff_full(value):
    """Leaves out what the preview copies from the form beside it."""
    value = {**value, "state": shown_state(value)}
    preview = typed(value, "preview", dict)
    shown = {**select(value, ("input",)), **select(typed(value, "input", dict), ("explanation",))}
    copies = [key for key, item in shown.items() if key in preview and preview[key] == item]
    if copies:
        value["preview"] = {**{key: item for key, item in preview.items() if key not in copies}, "same_as_signoff": copies}
    return value


def _signoff_completion(signoff):
    result = {**_pick("id proposal_revision status_revision state decision_state execution_state")(signoff),
              "state": shown_state(signoff),
              **{key: signoff[key] for key in ("error", "apply_result") if signoff.get(key) is not None}}
    message = typed(signoff, "decision", dict).get("message_id")
    return {**result, "decision_message_id": message} if message else result


def _submission(name, submission):
    """A claim may take over half-handled work, whose clauses and dispositions must be copied exactly."""
    receipt, state = select(submission, ("id", "signoff_id")), submission["processing"]
    processing = _pick("status generation lease_until handled_at blocker")(state)
    if name == "signoffs_submission_claim":
        receipt.update(select(submission, ("input_kind", "payload")))
        processing.update(select(state, ("clauses", "dispositions")))
    elif name == "signoffs_submission_resolve":
        processing["clauses"] = [_pick("id kind followup_key")(row) for row in state.get("clauses") or ()]
    elif name == "signoffs_submission_handle":
        processing["dispositions"] = [_pick("clause_id kind ref reply_id reason")(row) for row in state.get("dispositions") or ()]
    return {**receipt, "processing": {key: item for key, item in processing.items() if item is not None}}


# Agents

_agent_fields = _pick("agent_id name role_id project_id project_slug state last_seen_at sessions inbox")
_session_fields = _pick("session_id runtime state last_seen_at work_revision items item_keys items_complete "
                        "items_replacement_safe checkpoint inbox_owner work_stale")


def _activity_agent(agent):
    row = _agent_fields(agent)
    _each_at(row, "sessions", _session_fields)
    return row


def _finding_key(issue):
    for key in ("finding_id", "check_key", "identity") if isinstance(issue, dict) else ():
        if isinstance(issue.get(key), (str, int)) and issue[key] != "":
            return key, issue[key]
    return None


def _agent_summary(agent):
    """Findings are merged over the sessions only when each states an identity and equal identities agree."""
    findings, merged, sessions = {}, True, agent.get("sessions", [])
    for session in sessions:
        checkpoint = typed(session, "checkpoint", dict) if isinstance(session, dict) else {}
        for issue in typed(checkpoint, "issues", list):
            key = _finding_key(issue)
            if key is None or findings.get(key, issue) != issue:
                merged = False
            else:
                findings[key] = issue

    def summary(session):
        view = _pick("session_id runtime state last_seen_at work_revision inbox_owner work_stale")(session)
        view["items"] = _each(session.get("items", []), _pick(
            "project_id project_slug task_id title task_status summary blocked blocked_reason"))
        checkpoint = session.get("checkpoint")
        if isinstance(checkpoint, dict):
            view["checkpoint"] = _pick("state last_checked_at outstanding_count")(checkpoint)
            if not merged and isinstance(checkpoint.get("issues"), list):
                view["checkpoint"]["issues"] = checkpoint["issues"]
        return view

    return {
        **_pick("agent_id name role_id project_id project_slug state last_seen_at inbox")(agent),
        "sessions": _each(sessions, summary), "work_items_complete": False, "work_items_replacement_safe": False,
        "not_included": ["expanded blocker records", "complete checkpoint inventory"],
        "checkpoint_findings": {
            "items": list(findings.values()), "complete": False, "note": "bounded observations; not a complete inventory",
        } if merged else {"not_included": "not deduplicated; finding identities were unavailable or observations differed; "
                                          "session findings retained"}}


def _bound_sessions(data):
    """The newest sessions come first."""
    cut = False

    def newest(agent):
        nonlocal cut
        sessions = typed(agent, "sessions", list)
        if len(sessions) <= ACTIVITY_SESSIONS:
            return agent
        cut = True
        return {**agent, "session_count": len(sessions), "sessions": sessions[:ACTIVITY_SESSIONS]}

    _each_at(data, "agents", newest)
    if cut:
        data["sessions_bounded"] = (
            f"at most the {ACTIVITY_SESSIONS} newest sessions of an agent; session_count says how many there are; "
            "response_detail=full reads every session")


def _config_summary(config):
    result = _pick("schema_version agent_id profile_revision name display_name status runtime project_id project_revision "
                   "configuration_revision context_refresh_required scope")(config)
    role, preparation = config.get("role"), config.get("preparation")
    if role is not None:
        result["role"] = select(role, ("id", "version")) if isinstance(role, dict) else role
    refresh = bool(config.get("context_refresh_required"))
    ready, status, problem = None, "unknown", refresh
    if isinstance(preparation, dict):
        ready, status = preparation.get("ready"), preparation.get("status")
        problem = refresh or ready is False or any(typed(preparation, key, list) for key in ("projection_drift", "missing_artifacts"))
    result["readiness"] = {"ready": ready, "status": status, "refresh_required": refresh, "problem": problem}
    if problem:
        result["readiness"]["next_read"] = (
            "agent_config_get response_detail=full for preparation diagnostics; response_detail=context without sections for "
            "mandatory rules")
    result["not_included"] = ["mandatory instructions", "tool inventory", "skills and paths", "package provenance",
                              "diagnostic preparation report", "work briefing"]
    return result


def _context_sections(mandatory, requested):
    preamble, *sections = re.split(r"(?m)^(?=## )", mandatory.get("rendered") or "")
    titles = [part.splitlines()[0][3:].strip() for part in sections]
    result = {
        **select(mandatory, ("bundle_hash", "character_count")),
        "rendered": preamble + "".join(part for title, part in zip(titles, sections) if title in requested),
        "omitted_sections": [
            {"section": title, "sha256": hashlib.sha256(part.encode()).hexdigest(), "characters": len(part)}
            for title, part in zip(titles, sections) if title not in requested]}
    unknown = [title for title in requested if title not in titles]
    return {**result, "unknown_sections": unknown} if unknown else result


def _config(config, detail, tool_names, sections):
    summary = _pick("schema_version agent_id profile_revision name display_name status runtime role scope assignment_brief "
                    "workspace project_id project_revision configuration_revision context_refresh_required plugins")(config)
    tools = config.get("tools", [])
    summary["tool_counts"] = dict(Counter(tool["effective_mode"] for tool in tools))
    summary["tool_inventory_omitted"] = True
    if tool_names is not None:
        named_by = [(tool, {tool["canonical_operation"], *tool.get("exposed_aliases", [])}) for tool in tools]
        summary["tools"] = [
            _pick("canonical_operation exposed_aliases effective_mode available denial_reason")(tool)
            for tool, names in named_by if not names.isdisjoint(tool_names)]
        summary["unknown_tools"] = [name for name in tool_names if not any(name in names for _, names in named_by)]
    if detail == "context":
        mandatory = config["mandatory_context"]
        summary["mandatory_context"] = (select(mandatory, ("rendered", "bundle_hash", "character_count")) if sections is None
                                        else _context_sections(mandatory, sections))
    summary["skills"] = [_pick("name description generated_path")(skill) for skill in config.get("skills", [])]
    preparation = config.get("preparation", {})
    summary["preparation"] = {
        **_pick("ready status projection_drift missing_artifacts")(preparation),
        "runtimes": {runtime: select(report, ("ready", "projection_drift"))
                     for runtime, report in preparation.get("runtimes", {}).items()}}
    return summary


# Mail accounts, conversations and timelines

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


def _mail_folder(folder):
    return {**select(folder, ("id", "name", "role")),
            **{key: folder[key] for key in ("totalEmails", "unreadEmails", "totalThreads", "unreadThreads")
               if type(folder.get(key)) is int}}


def _mail_account(data):
    if isinstance(data.get("folders"), list) or isinstance(data.get("identities"), list):
        _each_at(data, "folders", _mail_folder)
        _each_at(data, "identities", _pick("id email name"))
        data["not_included"] = ["folder rights, parents and ordering", "identity reply-to and bcc"]
        data["next_read"] = ("fastmail_folders_list or fastmail_identities_list read whole records; "
                             "response_detail=full reads the whole capability view")


def _filing(data):
    held = data.pop("state", None)
    data.pop("text", None)
    if isinstance(held, dict):
        data["standing"] = {
            key: len(held.get(key) or []) if key in ("decisions", "facts", "questions") else bool(held.get(key))
            for key in ("goal", "decisions", "facts", "progress", "questions")}
    data["next_read"] = "timeline_get reads what holds now, with the ids timeline_file removes, answers and drops by"


# Default values

# These flags mean "no" when absent; any other false is an answer.
ELIDE_FALSE_KEYS = frozenset("""closed paused archived snoozed has_more metadata_stale blocked stale inbox_owner work_stale is_owner
    title_truncated""".split())
# Authored or arbitrary data, where empty, null and false are values.
ELIDE_PRESERVED_KEYS = frozenset("""attention attribution body cells content custom_fields data_json deferred_until metadata notes
    output payload reason references requested_response source summary values""".split())
_PRESERVED = {
    **dict.fromkeys(SUBMISSION_WRITES, "submission"),
    **dict.fromkeys(TASK_WRITES | {"tasks_get", "tasks_list", "tasks_overview"}, "fields"),
    **dict.fromkeys(SIGNOFF_COMPLETION_WRITES, "error apply_result"),
    "tasks_outcome_report": "fields outcomes warning warnings error errors",
    "inbox_list": "mail input",
    "signoffs_get": "brief_page after input decision submission",
    "signoffs_list": "input decision",
    "agents_activity_list": "items item_keys"}
_SUMMARY_PRESERVED = {
    "agents_activity_list": "items item_keys checkpoint_findings context reference scope next_cursor next_offset has_more "
                            "project_id",
    "agent_config_get": "scope readiness"}


def _elide(value, preserved):
    if isinstance(value, dict):
        slim = {}
        for key, child in value.items():
            if key not in preserved:
                child = _elide(child, preserved)
                empty = child is None or child == "" or isinstance(child, (list, dict)) and not child
                if empty or child is False and key in ELIDE_FALSE_KEYS:
                    continue
            elif child is None and key == "output":
                continue        # nothing was returned; what is in one stands as it is
            slim[key] = child
        return slim
    return [_elide(item, preserved) for item in value] if isinstance(value, (list, tuple)) else value


# Presentation

_table_row = _pick("id position revision cells")
_VIEWS = {
    **dict.fromkeys(SIGNOFF_COMPLETION_WRITES, [(_one_at, "signoff", _signoff_completion)]),
    "agents_messages_list": [(_each_at, "items", _message)],
    "agents_message_recipients": [(_each_at, "items", _pick("agent_id name role_id project_id project_slug group"))],
    "agents_message_send": [
        (_one_at, "message", _pick("id event_id thread_id created_at recipient_id recipient_name"))],
    "tables_rows_list": [(_each_at, "items", _table_row)],
    "sessions_list": [(_each_at, "sessions", _session_row)],
    "sessions_get": [(_one_at, "session", _session_detail)],
    "tasks_list": [(_each_at, "tasks", _task_row)],
    "tasks_notes_list": [(_each_at, "notes", _task_note)],
    "tasks_thread_get": [(_each_at, "notes", _thread_entry)],
    "inbox_resolve": [(_each_at, "saved", _pick("clause kind id"))],
    "signoffs_input_create": [(_one_at, "signoff", _pick("id title state review_scope report_task"))]}


def _compact(name, data, detail, tool_names, sections, arguments, handovers):
    """May change the top level of ``data``."""
    for project_at, key, project in _VIEWS.get(name, ()):
        project_at(data, key, project)
    if name in TASK_WRITES:
        whole = data.get("task")
        _one_at(data, "task", lambda task: task_receipt(name, task, arguments))
        if data.get("task") is not whole:       # a receipt; a whole Task keeps the list beside its notes
            drop_handover_index(data)
    elif name in SUBMISSION_WRITES and isinstance(data.get("submission"), dict):
        if isinstance(data["submission"].get("processing"), dict):
            data["submission"] = _submission(name, data["submission"])
        if name == "signoffs_submission_track":
            _one_at(data, "task", _pick("id project_id revision status"))
    match name:
        case "signoffs_list":
            if "execution_counts" in data:
                # Counted by the state each card shows: an approved message still held back is not carried out.
                counts = Counter(dict.fromkeys(data["counts"], 0))
                for found in data.pop("execution_counts"):
                    counts[shown_state(found)] += found["n"]
                data["counts"] = dict(counts)
            _each_at(data, "items", _signoff_row)
        case "signoffs_get" if isinstance(data.get("signoff"), dict):
            data["signoff"], submission = _signoff_detail(data["signoff"]), data.get("submission")
            if isinstance(submission, dict) and isinstance(submission.get("proposal"), dict):
                proposal = dict(submission["proposal"])
                if proposal.pop("preview_json", None) is not None:
                    proposal["read"] = "response_detail=full for the frozen proposal"
                data["submission"] = {**submission, "proposal": proposal}
        case "inbox_list" if "input" in data:
            data["asks"] = [{**ask, "text": ask["text"][:INBOX_ASK_TEXT], "text_cut": True}
                            if len(ask["text"]) > INBOX_ASK_TEXT else ask for ask in data["asks"]]
        case "inbox_list":
            _each_at(data, "items", _inbox_event)
        case "agents_activity_list":
            _each_at(data, "agents", _activity_agent)
            _bound_sessions(data)
        case "conversation_history_search" if isinstance(data.get("items"), list):
            return _conversation_view(data)
        case "tables_rows_list" if isinstance(data.get("items"), list) and len(data["items"]) > TABLE_WHOLE_ROWS:
            data["items"], cut = _table_cells(data["items"])
            if cut:
                data["cells_cut"] = {"count": cut, "read": "equals or query for one row, or response_detail=full"}
        case "tables_list" if isinstance(data.get("items"), list):
            data.update(items=[_table_summary(item) for item in data["items"]], read="tables_get returns one whole")
        case "schedules_list" if isinstance(data.get("schedules"), list):
            data.update(schedules=[_schedule_row(item) for item in data["schedules"]],
                        read="schedules_get returns one whole")
        case "schedules_get" if isinstance(data.get("recent_firings"), list):
            data["recent_firings"] = _schedule_firings(data["recent_firings"])
        case "fastmail_capabilities_get":
            _mail_account(data)
        case "timeline_file" | "timeline_file_answer" if isinstance(data.get("filed"), dict):
            _filing(data)
        case "tasks_get" if isinstance(data.get("task"), dict):
            data["task"] = _task_decision(data["task"], arguments or {}, handovers)
        case "tasks_overview" if data.get("view") == "holders" and isinstance(data.get("holders"), list):
            _bounded_holders(data)
        case "tables_rows_write" if isinstance(data.get("rows"), list):
            data["rows"] = [_pick("id table_id revision created_by updated_by")(row) for row in data["rows"]]
            _one_at(data, "table", _pick("id revision title archived"))
        case "work_review_get":
            return _bounded_review(data)
        case "operations_describe" if isinstance(data.get("tools"), list) and len(data["tools"]) > 1:
            _each_at(data, "tools", lambda tool: {key: item for key, item in tool.items() if key != "input_schema"})
        case "agent_config_get" if isinstance(data.get("effective_config"), dict):
            data["effective_config"] = _config(data["effective_config"], detail, tool_names, sections)
            data.pop("work_briefing", None)
    return data


def present(name, value, detail="compact", *, tool_names=None, sections=None, arguments=None):
    handovers = ()
    if name == "tasks_get" and isinstance(value.get("data"), dict) and "handover_notes" in value["data"]:
        # Only this projection uses the list; every note it leaves in is shown as it is.
        value = {**value, "data": dict(value["data"])}
        handovers = frozenset(value["data"].pop("handover_notes"))
    if detail == "full":
        data = value.get("data") if name == "signoffs_get" and isinstance(value, dict) and value.get("status") == "ok" else None
        if isinstance(data, dict) and isinstance(data.get("signoff"), dict):
            return {**value, "data": {**data, "signoff": _signoff_full(data["signoff"])}}
        return value
    if name not in COMPACT_OPERATIONS or value.get("status") != "ok" or not isinstance(data := value.get("data"), dict):
        return value
    data, preserved = dict(data), _PRESERVED
    if detail != "summary":
        data = _compact(name, data, detail, tool_names, sections, arguments, handovers)
    else:
        preserved = _PRESERVED | _SUMMARY_PRESERVED
        if name == "agents_activity_list":
            data["agents"] = _each(data.get("agents", []), _agent_summary)
            _bound_sessions(data)
        elif name == "agent_config_get" and isinstance(data.get("effective_config"), dict):
            data["effective_config"] = _config_summary(data["effective_config"])
            data.pop("work_briefing", None)
    data = _elide(data, ELIDE_PRESERVED_KEYS.union(preserved.get(name, "").split()))
    return {**value, "data": data, "response_detail": detail}


def finalize(value):
    if not isinstance(value, dict) or value.get("status") == "error":
        return value
    dropped = {"request_id"}
    if not value.get("context_refresh_required"):
        dropped |= {"configuration_revision", "context_refresh_required"}
    if not value.get("warnings"):
        dropped.add("warnings")
    slim = {key: item for key, item in value.items() if key not in dropped}
    data = slim.get("data")
    if isinstance(data, dict) and isinstance(data.get("results"), list) and all(isinstance(row, dict) for row in data["results"]):
        slim["data"] = {**data, "results": [
            {**row, "result": finalize(row["result"])} if isinstance(row.get("result"), dict) and "status" in row["result"]
            else row for row in data["results"]]}
    return slim


# Public ids

INTERNAL_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TIMELINE_ID = re.compile(r"[0-9a-f]{8}")
TIMELINE_OPERATIONS = frozenset({"timeline_get", "timeline_file", "timeline_file_answer"})
TIMELINE_ID_FIELDS = frozenset("""id removes_id question_id removed_by answer_entry_id entry_id stands_as entries questions
    closed""".split())
TASK_ID_FIELDS = frozenset({"task_id", "task_ids", "parent_task_id", "worker_task_id", "worker_task_ids"})
# Inside an object that is a Task, these name Tasks too.
TASK_REFERENCE_FIELDS = frozenset({"id", "parent_id", "blocked_by", "blocks", "blockers"})
# The answers a program reads, not an agent, so their ids stay whole: the native toolkit helper (``qorqut.agentic.client``)
# compares these with its registration and saves them in the workflow runs it starts.
PROGRAM_OPERATIONS = frozenset({"agentic_access"})
# Authored text whose last page may happen to be one whole id.
AUTHORED_PAGES = {("signoffs_get", "brief_text"), ("context_get", "body")}


def _id_kind(operation, key, value, in_task):
    if operation in PROGRAM_OPERATIONS or (operation, key) in AUTHORED_PAGES:
        return None
    if key in TASK_ID_FIELDS or in_task and key in TASK_REFERENCE_FIELDS:
        return "task"
    if INTERNAL_ID.fullmatch(value):
        return "record"
    if operation in TIMELINE_OPERATIONS and key in TIMELINE_ID_FIELDS and TIMELINE_ID.fullmatch(value):
        return "timeline"
    return None


def _rename(value, operation, name_of):
    """``name_of(kind, id)`` answers the new text or None."""
    def walk(value, key, in_task, in_mail):
        if isinstance(value, dict):
            in_task = {"title", "status"} <= value.keys() or value.get("type") == "task"
            arrival = operation == "inbox_list" and _is_mail_arrival(value)
            # Mail headers are a stranger's text, even one that looks like an id.
            kept = BOUND_PROTECTED_KEYS | {"address", "sender", "subject"} if in_mail else BOUND_PROTECTED_KEYS
            return {name: child if name in kept else walk(child, name, in_task, in_mail or arrival and name == "mail")
                    for name, child in value.items()}
        if isinstance(value, list):
            return [walk(item, key, in_task, in_mail) for item in value]
        kind = _id_kind(operation, key, value, in_task) if isinstance(value, str) else None
        name = name_of(kind, value) if kind else None
        return value if name is None else name

    return walk(value, None, False, False)


def internal_ids(value, operation=None):
    """``(kind, id)`` pairs in reading order; kind is task, record or timeline."""
    found = {}

    def collect(kind, identity):
        found.setdefault(identity, kind)

    _rename(value, operation, collect)
    return [(kind, identity) for identity, kind in found.items()]


def internal_text_ids(text):
    return [("record", identity) for identity in dict.fromkeys(INTERNAL_ID.findall(text))]


def named(value, names, operation=None):
    """``names`` maps internal to public ids."""
    return _rename(value, operation, lambda kind, identity: names.get(identity)) if names else value


def named_text(text, names):
    return INTERNAL_ID.sub(lambda match: names.get(match[0], match[0]), text) if names else text


# Wire text and its size limit

class _TextDumper(yaml.SafeDumper):
    pass


def _text_scalar(dumper, value):
    # YAML would read NEL as a line break unless it is escaped inside double quotes.
    style = '"' if "\x85" in value else "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_TextDumper.add_representer(str, _text_scalar)


def serialize(value):
    if isinstance(value, dict) and value.get("response_detail") == "text" and value.get("status") != "error":
        rest = {key: item for key, item in value.items() if key != "response_detail"}
        return "response_detail: text\n" + yaml.dump(rest, Dumper=_TextDumper, sort_keys=False, allow_unicode=True, width=100000)
    return json.dumps(value, separators=(",", ":"))


# In the order an agent should reach for them.
NARROWING_ARGUMENTS = """limit cursor position offset projection response_detail text_limit max_chars text_cursor history_limit
    history_cursor sections tool_names columns fields state since until hours q query search""".split()
BOUND_NOTICE_KEY = "result_cut"
_CUT_TEXT_FLOOR = 400
_CUT_MARK = " …[cut: see result_cut]"


def _unprotected(value):
    if isinstance(value, dict):
        return {key: _unprotected(item) for key, item in value.items() if key not in BOUND_PROTECTED_KEYS}
    return [_unprotected(item) for item in value] if isinstance(value, list) else value


def _json_size(value):
    return len(json.dumps(value, separators=(",", ":"), default=str))


def _path(steps):
    return "".join(f"[{step}]" if isinstance(step, int) else f".{step}" for step in steps).removeprefix(".")


def _at(value, steps):
    try:
        for step in steps:
            value = value[step]
        return value
    except (LookupError, TypeError):
        return None


def _largest(value):
    """``(size, path, holder, key)``; size 0 when nothing is worth cutting."""
    best = {list: (0,), str: (0,)}
    stack = [(value, (), None, None)]
    while stack:
        item, where, holder, key = stack.pop()
        size, kind = 0, list
        if isinstance(item, dict):
            stack += [(child, (*where, name), item, name) for name, child in item.items()
                      if name not in BOUND_PROTECTED_KEYS and name != BOUND_NOTICE_KEY]
        elif isinstance(item, list):
            size = _json_size(item) if len(item) > 1 else 0
            stack += [(child, (*where, index), item, index) for index, child in enumerate(item)]
        elif isinstance(item, str) and len(item) > _CUT_TEXT_FLOOR:
            size, kind = len(item), str
        if size > best[kind][0]:
            best[kind] = size, where, holder, key
    return max(best[list], best[str], key=lambda found: found[0])


def _cut_largest(work, excess, cuts):
    """In place; ``cuts`` keeps the first length by path."""
    size, *found = _largest(work)
    if not size:
        return False
    where, holder, key = found
    item = holder[key]
    cuts.setdefault(where, len(item))
    if isinstance(item, str):
        holder[key] = item[:max(_CUT_TEXT_FLOOR // 2, size - excess - 80)].removesuffix(_CUT_MARK) + _CUT_MARK
    else:
        ends = accumulate((_json_size(entry) + 1 for entry in item), initial=2)
        fitting = sum(1 for _ in takewhile((size - excess).__ge__, ends)) - 1
        holder[key] = item[:max(1, min(fitting, len(item) - 1))]
    return True


def _recount_inbox(original, data):
    """In place; True when events were cut."""
    items = data["items"]
    trimmed = len(items) < len(original["items"])
    if trimmed and items and isinstance(items[-1], dict) and isinstance(items[-1].get("id"), int):
        data["next_cursor"] = items[-1]["id"]
    for item, before in zip(items, original["items"]):
        mail = item.get("mail") if isinstance(item, dict) else None
        if isinstance(mail, dict):
            _count_headers(mail)
            cut = mail["shown"] < before["mail"]["shown"] or len(mail["mailboxes"]) < len(before["mail"]["mailboxes"])
            if cut and isinstance(item.get("id"), int) and item["id"] > 0:
                mail["read"] = {"operation": "inbox_list",
                                "arguments": {"after": item["id"] - 1, "limit": 1, "response_detail": "text"}}
    return trimmed


def _recovery(data, narrowing, inbox):
    data = data if isinstance(data, dict) else {}
    if typed(data, "signoff", dict).get("operation_name") == "brief_submit" and "brief_cursor" in narrowing:
        return {"narrow_with": ["brief_cursor"], "retry": {"brief_cursor": "start"},
                "note": "Discard the partial brief. Repeat signoffs_get with the same signoff_id and brief_cursor='start', "
                        "then follow brief_page.next_cursor to the end."}
    note = instruction_text("mcp-presentation-result-cut-to-fit-the-size-limit")
    if "max_chars" in narrowing and isinstance(data.get("document"), dict):
        # The page's own cursor already points behind the part that is cut here.
        note = ("Repeat this document read with the same input cursor and a smaller max_chars. "
                "Use next_cursor only after receiving an uncut page.")
    elif inbox:
        note = ("Follow any next_cursor as after to continue the inbox. For shortened details, use the original after and a "
                "smaller event limit or follow mail.read as a standalone call, keeping the same scope. The mail notice is a "
                "sample; other headers are in the authorized mailbox.")
    return {"narrow_with": [name for name in NARROWING_ARGUMENTS if name in narrowing], "note": note}


def _with_notice(value, notice):
    return {**select(value, ("status",)), BOUND_NOTICE_KEY: notice, **{key: item for key, item in value.items() if key != "status"}}


def bound(value, *, narrowing=(), budget=RESULT_CHARACTER_BUDGET, operation=None):
    """``(value, notice)``, the notice None when nothing was cut. ``narrowing`` only needs ``in``."""
    if not isinstance(value, dict):
        return value, None
    measured = _unprotected(value)
    full = len(serialize(measured))
    if full <= budget:
        return value, None
    data = value.get("data")
    inbox = (operation == "inbox_list" and value.get("response_detail") in ("compact", "text")
             and isinstance(data, dict) and isinstance(data.get("items"), list))
    recovery, facts = _recovery(data, narrowing, inbox), {
        "reason": "result_too_large", "full_characters": full, "limit": budget}
    # Cuts are sized on JSON; text detail is sent as YAML, so sizes are scaled to that.
    ratio = full / max(_json_size(measured), 1)
    work, cuts, target = copy.deepcopy(value), {}, budget - RESULT_NOTICE_ROOM
    for _ in range(3):
        for _ in range(40):
            size = _json_size(_unprotected(work)) * ratio
            if size <= target or not _cut_largest(work, int((size - target) / ratio) + 1, cuts):
                break
        trimmed = inbox and _recount_inbox(data, work["data"])
        left = [(_path(where), _at(work, where), total) for where, total in cuts.items()]
        lists = [{"path": path, "returned": len(item), "of": total} for path, item, total in left if isinstance(item, list)]
        texts = [{"path": path, "returned_characters": len(item) - len(_CUT_MARK), "of_characters": total}
                 for path, item, total in left if isinstance(item, str)]
        notice = {key: item for key, item in {**facts, "lists": lists, "texts": texts, **recovery}.items() if item != []}
        if trimmed:
            notice["retry"] = {"limit": len(work["data"]["items"])}
        elif not inbox and lists and "limit" in narrowing:
            notice["retry"] = {"limit": min(row["returned"] for row in lists)}
        result = _with_notice(work, notice)
        if len(serialize(_unprotected(result))) <= budget:
            return result, notice
        target = int(target * 0.8)
    # Nothing sensible is left to cut: name the parts instead of sending what a harness refuses.
    outline = {"characters": full}
    if isinstance(data, dict):
        outline = {key: {"characters": _json_size(_unprotected(item))} for key, item in data.items()}
    if inbox:
        recovery.update(retry={"limit": 1}, note=(
            "No inbox events were delivered. Do not advance the cursor. Repeat with the same input after and scope, using "
            "limit=1. If one event is still too large, try response_detail=text."))
    notice = {**facts, "outline": outline, **recovery}
    return _with_notice({**{key: item for key, item in value.items() if key != "data"}, "data": {}}, notice), notice
