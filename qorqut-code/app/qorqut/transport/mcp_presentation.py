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

from qorqut_operations.contracts import DomainError


TASK_WRITES = frozenset({"tasks_create", "tasks_update", "tasks_assign", "tasks_complete", "tasks_comment", "tasks_delegate"})
SIGNOFF_COMPLETION_WRITES = frozenset({
    "signoffs_reject", "signoffs_input_cancel", "signoffs_input_answer_delegated"})
RECEIPT_WRITES = frozenset({"agents_message_send", "signoffs_input_create", "brief_submit"})
INDEX_READS = frozenset({"signoffs_list", "signoffs_get", "inbox_list", "agents_activity_list",
    "agents_messages_list", "agents_message_recipients", "broadcast_recipients", "tables_rows_list",
    "tasks_get", "tasks_notes_list", "operations_describe"})
# Already-lean reads gain default elision and the full-detail escape hatch only.
ELIDE_ONLY_READS = frozenset({"tasks_overview", "assignees_list", "tables_list"})
COMPACT_OPERATIONS = (TASK_WRITES | RECEIPT_WRITES | INDEX_READS | SIGNOFF_COMPLETION_WRITES
    | ELIDE_ONLY_READS | {"tasks_list", "tables_rows_write", "agent_config_get"})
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
    "attention", "attribution", "body", "cells", "content", "custom_fields", "data_json", "delegation_attribution",
    "deferred_until",
    "metadata", "notes", "payload", "reason", "references", "requested_response", "source",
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
TASK_FIELDS = ("id", "project_id", "project_name", "revision", "title", "status", "work_status", "input_needed", "input_requests", "input_version", "input_request_missing", "due", "follow_up", "snoozed_until", "snoozed", "assignee_ids", "assignees", "blocked_by", "blockers",
    "unresolved_blockers", "blocks", "parent", "kind", "closed", "paused", "archived", "tags", "created_by", "updated_at",
    "worker_ids", "status_line", "next_step", "stalled")
SIGNOFF_FIELDS = ("id", "review_project_id", "review_scope", "proposal_revision", "payload_hash", "status_revision",
    "state", "decision_state", "actionable", "execution_state", "category", "input_kind", "operation_name", "operation_version",
    "title", "report_task", "proposer_principal_id", "proposer_agent_id", "proposer_display_name",
    "initiated_by_principal_id", "initiated_by_display_name", "attention", "job_id",
    "created_at", "updated_at", "updated_sequence", "supersedes_id", "superseded_by_id", "legacy_review_routing")
MESSAGE_RECEIPT_FIELDS = ("id", "event_id", "thread_id", "created_at", "recipient_id", "recipient_name")
# Index rows keep identities/revisions the agent passes back and the human-readable
# columns; duplicated identity spellings, per-row attribution and echoed parent IDs
# are read through the full-detail escape hatch or the record's own read tool.
SIGNOFF_INDEX_FIELDS = ("id", "review_scope", "proposal_revision", "status_revision", "state",
    "decision_state", "actionable", "execution_state", "category", "input_kind", "operation_name", "title", "report_task",
    "proposer_agent_id", "proposer_display_name", "initiated_by_display_name",
    "attention", "job_id", "outcome", "created_at", "updated_at", "supersedes_id", "superseded_by_id")
INBOX_EVENT_FIELDS = ("id", "source_type", "source_id", "event_type", "summary", "created_at",
    "project_id", "project_slug", "actor_name", "message", "source", "entries", "entries_more")
# A reminder event's compact pointer: the identities the reminder operations take back, the due time, the explicit urgency and
# the recipient-authorized link. The text is already the event summary.
REMINDER_POINTER_FIELDS = ("reminder_id", "occurrence_id", "revision", "due_at", "time_critical", "project_id")
REMINDER_LINK_FIELDS = ("type", "id", "project_id")
REMINDER_VALUE_LIMIT = 200
MESSAGE_ITEM_FIELDS = ("id", "event_id", "thread_id", "reply_to", "sender_id", "sender_name",
    "recipient_id", "recipient_name", "current_sender_id", "current_sender_name", "current_recipient_id",
    "current_recipient_name", "counterpart_id", "body", "summary", "created_at", "acknowledged_at", "outcome",
    "delegation_attribution", "author_id", "recorder_id", "recorder_name", "attribution")
ACTIVITY_AGENT_FIELDS = ("agent_id", "name", "role_id", "project_id", "project_slug",
    "state", "last_seen_at", "sessions", "inbox", "current_work")
ACTIVITY_SESSION_FIELDS = ("session_id", "runtime", "state", "last_seen_at", "work_revision",
    "items", "item_keys", "items_complete", "items_replacement_safe", "checkpoint", "inbox_owner", "work_stale")
RECIPIENT_FIELDS = ("agent_id", "name", "role_id", "project_id", "project_slug", "group")
TABLE_ROW_FIELDS = ("id", "position", "revision", "cells")
TASK_NOTE_FIELDS = ("id", "body", "created_by_name", "author_id", "recorder_id", "recorder_name", "attribution", "created_at", "refs",
                    "audience")


def select(value, keys):
    return {key: value[key] for key in keys if key in value}


def message_item(value):
    """Compact message; current participants appear only when they differ from the originals."""
    item = select(value, MESSAGE_ITEM_FIELDS)
    for side in ("sender", "recipient"):
        if item.get(f"current_{side}_id") == item.get(f"{side}_id"):
            item.pop(f"current_{side}_id", None)
            item.pop(f"current_{side}_name", None)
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
    if key in TASK_ID_FIELDS or (task and key in TASK_REFERENCE_FIELDS):
        return "task"
    if INTERNAL_ID.fullmatch(value):
        return "record"
    if operation in TIMELINE_OPERATIONS and key in TIMELINE_ID_FIELDS and TIMELINE_ID.fullmatch(value):
        return "timeline"
    return None


def _walk(value, key, operation, task, name_of):
    """``value`` with each string the walk names replaced; ``name_of(kind, value)`` answers the replacement or None."""
    if isinstance(value, dict):
        # A Task read carries its title and status, and an item names its Task by type: inside either, the id keys name Tasks.
        inside_task = TASK_OBJECT_FIELDS <= value.keys() or value.get("type") == "task"
        return {child_key: (child if child_key in BOUND_PROTECTED_KEYS
                            else _walk(child, child_key, operation, inside_task, name_of))
                for child_key, child in value.items()}
    if isinstance(value, list):
        return [_walk(item, key, operation, task, name_of) for item in value]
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
    # to quoting when the text cannot be a block scalar.
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)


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
NARROWING_ARGUMENTS = ("limit", "cursor", "position", "offset", "projection", "response_detail", "text_limit",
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


def bound(value, *, narrowing=(), budget=RESULT_CHARACTER_BUDGET):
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
        notice = {"reason": "result_too_large", "full_characters": full, "limit": budget,
            "lists": [{"path": _path(where), "returned": len(_at(work, where)), "of": total} for where, total in lists.items()
                      if _at(work, where) is not None],
            "texts": [{"path": _path(where), "returned_characters": len(_at(work, where)) - len(_CUT_MARK), "of_characters": total}
                      for where, total in texts.items() if _at(work, where) is not None],
            "narrow_with": [name for name in NARROWING_ARGUMENTS if name in narrowing],
            "note": instruction_text('mcp-presentation-result-cut-to-fit-the-size-limit')}
        if "limit" in narrowing and notice["lists"]:
            notice["retry"] = {"limit": min(row["returned"] for row in notice["lists"])}
        notice = {key: item for key, item in notice.items() if item != []}
        # The notice comes before the data, so a reader meets it before the shortened lists and texts.
        result = {**{key: work[key] for key in ("status",) if key in work}, BOUND_NOTICE_KEY: notice,
                  **{key: item for key, item in work.items() if key != "status"}}
        if len(serialize(_unprotected(result))) <= budget:
            return result, notice
        target = int(target * 0.8)
    # Nothing left to shorten sensibly: say what the result holds instead of sending something a harness will refuse.
    data = value.get("data")
    outline = ({key: {"characters": _json_size(_unprotected(item))} for key, item in data.items()}
               if isinstance(data, dict) else {"characters": full})
    notice = {"reason": "result_too_large", "full_characters": full, "limit": budget, "outline": outline,
        "narrow_with": [name for name in NARROWING_ARGUMENTS if name in narrowing],
        "note": instruction_text('mcp-presentation-result-cut-to-fit-the-size-limit')}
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


def elide(value, *, preserved_keys=ELIDE_PRESERVED_KEYS):
    """Drop empty/default fields from a compact projection; absence means default."""
    if isinstance(value, dict):
        slimmed = {}
        for key, child in value.items():
            if key in preserved_keys:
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
    if name in SIGNOFF_COMPLETION_WRITES:
        return instruction_text('mcp-presentation-returns-a-short-decision-execution-receipt-approval')
    if name == "agents_message_send":
        return instruction_text('mcp-presentation-returns-a-delivery-receipt-message-thread-event')
    if name in {"signoffs_input_create", "brief_submit"}:
        return instruction_text('mcp-presentation-returns-the-created-signoff-s-status-index')
    if name in SUMMARY_OPERATIONS:
        return instruction_text('mcp-presentation-compact-index-by-default-response-detail-summary')
    if name == "tasks_get":
        return instruction_text('mcp-presentation-note-text-is-complete-omitted-per-note')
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
        if isinstance(agent.get("current_work"), dict):
            # A worker's one shared assignment is small and authoritative; only its expanded blocker records are left out.
            work = agent["current_work"]
            row["current_work"] = {**select(work, ("revision", "item_key", "updated_at", "reviewed_at", "stale")),
                "item": _activity_work_item(work.get("item"))}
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
    if name in {"signoffs_get", "signoffs_list"}:
        preserved.update({"input", "decision"})
    # Task custom fields are authored data, but structured signoff previews use
    # a controlled `fields` list whose unchanged entries are intentionally
    # compacted by preview_change(). Keep those rules operation-specific.
    if name in {"tasks_get", "tasks_list", "tasks_overview"}:
        preserved.update({"fields", "custom_fields"})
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
    if detail == "full" or name not in COMPACT_OPERATIONS or value.get("status") != "ok":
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
        return {**message_view(item), **({"reminder": reminder_item(item["reminder"])} if isinstance(item.get("reminder"), dict) else {})}

    def session_views(item):
        if not isinstance(item.get("sessions"), list):
            return {}
        return {"sessions": [select(row, ACTIVITY_SESSION_FIELDS) if isinstance(row, dict) else row
                             for row in item["sessions"]]}

    def note_views(item):
        if not isinstance(item.get("notes"), list):
            return {}
        return {"notes": [select(row, TASK_NOTE_FIELDS) if isinstance(row, dict) else row
                          for row in item["notes"]]}

    data = dict(original)
    if detail == "summary":
        if name == "agents_activity_list":
            data = _activity_summary(data)
        elif name == "agent_config_get" and isinstance(data.get("effective_config"), dict):
            data["effective_config"] = _config_summary(data["effective_config"])
            data.pop("work_briefing", None)
        return {**value, "data": elide(data, preserved_keys=_preserved_keys(name, detail)), "response_detail": detail}
    if name in SIGNOFF_COMPLETION_WRITES and isinstance(data.get("signoff"), dict):
        data["signoff"] = _signoff_completion(data["signoff"])
    elif name == "signoffs_list":
        rows("items", SIGNOFF_INDEX_FIELDS)
    elif name == "signoffs_get" and isinstance(data.get("signoff"), dict):
        # Decision bindings (payload_hash, revisions) and approval evidence
        # (input, platform, decision) stay whole; the preview keeps one
        # encoding per change and marks bounded values explicitly.
        signoff = dict(data["signoff"])
        preview = signoff.get("preview")
        if isinstance(preview, dict) and isinstance(preview.get("changes"), list):
            signoff["preview"] = {**preview, "changes": [preview_change(item) for item in preview["changes"]]}
        data["signoff"] = signoff
    elif name == "inbox_list":
        rows("items", INBOX_EVENT_FIELDS, inbox_view)
    elif name == "agents_messages_list" and isinstance(data.get("items"), list):
        data["items"] = [message_item(item) if isinstance(item, dict) else item for item in data["items"]]
    elif name == "agents_activity_list":
        rows("agents", ACTIVITY_AGENT_FIELDS, session_views)
    elif name in {"agents_message_recipients", "broadcast_recipients"}:
        rows("items", RECIPIENT_FIELDS)
    elif name == "tables_rows_list":
        rows("items", TABLE_ROW_FIELDS)
        rows("rows", TABLE_ROW_FIELDS)
    elif name == "tasks_get" and isinstance(data.get("task"), dict):
        data["task"] = {**data["task"], **note_views(data["task"])}
    elif name == "tasks_notes_list":
        rows("notes", TASK_NOTE_FIELDS)
        rows("items", TASK_NOTE_FIELDS)
    elif name == "operations_describe" and isinstance(data.get("tools"), list):
        # A multi-tool probe answers availability/permission; the exact schema
        # comes from a single-name call or full detail.
        if len(data["tools"]) > 1:
            data["tools"] = [{key: item for key, item in tool.items() if key != "input_schema"}
                             if isinstance(tool, dict) else tool for tool in data["tools"]]
    elif name in TASK_WRITES and isinstance(data.get("task"), dict):
        task = data["task"]
        data["task"] = select(task, TASK_FIELDS)
        data["task"]["note_count"] = task.get("note_count", len(task.get("notes", [])))
    elif name == "tasks_list" and isinstance(data.get("tasks"), list):
        data["tasks"] = [{**select(task, TASK_FIELDS), "note_count": task.get("note_count", len(task.get("notes", [])))}
                         for task in data["tasks"]]
    elif name == "agents_message_send" and isinstance(data.get("message"), dict):
        data["message"] = select(data["message"], MESSAGE_RECEIPT_FIELDS)
    elif name in {"signoffs_input_create", "brief_submit"} and isinstance(data.get("signoff"), dict):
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
