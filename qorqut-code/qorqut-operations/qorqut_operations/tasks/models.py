from __future__ import annotations

from datetime import date, datetime
from graphlib import CycleError, TopologicalSorter
import re

from qorqut_operations.contracts import utc_text
from .record_types import NO_RECORD_TYPES
from .schema import CLOSED_STATES, KINDS, PAUSED_STATES, STATES
from .types import attributes, custom_fields, require, validate_attributes

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
FIELD_TYPES = ("string", "int", "bool", "date", "enum")
RESERVED_FIELD_NAMES = {
    "id", "title", "status", "assignee_id", "assignee_ids", "archived", "owner", "tags", "due", "blocked_by", "fields", "notes",
    "worker_ids", "workers", "user_needed", "latest_completed_at", "revision", "kind", "parent_id", "snoozed_until", "snooze",
    "note", "note_refs", "summary", "relay", "focus"}
DEFAULT_STATE = "open"
STATE_DEFINITIONS = [{"name": name, "kind": "closed" if name in CLOSED_STATES else "open",
                      **({"default": True} if name == DEFAULT_STATE else {}), **({"paused": True} if name in PAUSED_STATES else {})}
                     for name in STATES]
TAG_REFERENCE = {"source": "catalog", "operation": "tags_list"}
DEFAULT_CONFIG = {"v": 1, "fields": {}}


def full_config(fields) -> dict:
    """The configuration as callers read it; only the field definitions differ between scopes."""
    return {"v": 1, "states": [{**state} for state in STATE_DEFINITIONS], "tags": {**TAG_REFERENCE}, "fields": {**fields}}


def stored_fields(config) -> dict:
    fields = (config or {}).get("fields")
    return fields if isinstance(fields, dict) else {}


def field_name_accepted(name) -> bool:
    return isinstance(name, str) and NAME.fullmatch(name) is not None and name not in RESERVED_FIELD_NAMES


def definition_problem(spec):
    """The key of the definition that is wrong, "type" or "values", or None."""
    if not isinstance(spec, dict) or spec.get("type") not in FIELD_TYPES:
        return "type"
    values = spec.get("values")
    return "values" if spec["type"] == "enum" and not (isinstance(values, list) and values) else None


def validate_config(value) -> dict:
    """The field definitions of an update. ``states`` and ``tags`` may come back as they were read, but not changed."""
    require(isinstance(value, dict) and value.get("v") == 1 and value.keys() <= {"v", "states", "tags", "fields"},
            "Task configuration is {v:1, fields}; states are fixed and tags come from the shared catalog")
    require(value.get("states", STATE_DEFINITIONS) == STATE_DEFINITIONS,
            "Task states are fixed (" + ", ".join(STATES) + ") and cannot be reconfigured")
    require(value.get("tags", TAG_REFERENCE) == TAG_REFERENCE,
            "Task tags come from the shared tag catalog (tags_list/tags_create) and cannot be configured per scope")
    fields = value.get("fields", {})
    require(isinstance(fields, dict), "Task fields must be an object")
    for name, spec in fields.items():
        problem = definition_problem(spec) if field_name_accepted(name) else "name"
        require(problem != "values", "Enum task fields need permitted values")
        require(not problem, "Invalid custom task field")
    return fields


def is_date(value) -> bool:
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _has_type(value, spec):
    kind = spec["type"]
    if kind == "enum":
        return value in spec["values"]
    if kind in ("int", "bool"):
        return type(value) is {"int": int, "bool": bool}[kind]
    return kind != "string" or isinstance(value, str)


def validate_task(task, fields, stored=None, *, types=NO_RECORD_TYPES):
    """``fields`` are the definitions of the scope and ``types`` the active record types. What the ``stored`` row already holds
    stays valid while it does not change: a custom field without a definition, and a record type that is no longer active with
    all of its fields."""
    title, due = task["title"], task.get("due")
    require(isinstance(title, str) and title.strip() and "\n" not in title and "\r" not in title and len(title) <= 1000,
            "Task title must be a non-empty single line up to 1000 characters")
    require(task["status"] in STATES, "Task status must be one of " + ", ".join(STATES))
    require(task.get("kind", "ordinary") in KINDS, "Task kind must be ordinary or owner_request")
    require(due is None or is_date(due), "Task due date must be a real YYYY-MM-DD date")
    require(isinstance(task["fields_json"], dict), "Task fields must be an object")
    validate_attributes(task)
    typed = attributes(task)
    record_type = typed["record_type"]
    found = types.get(record_type)
    if found is not None:
        require(found.based_on == typed["task_type"], f"A {found.label} is a {found.based_on} record")
    inactive = record_type is not None and found is None
    require(not inactive or stored and attributes(stored)["record_type"] == record_type, f"Unknown record type: {record_type}")
    kept = stored.get("fields_json") if stored else None
    kept = kept if isinstance(kept, dict) else {}
    fields = types.fields_for(record_type, fields)
    for name, value in custom_fields(task).items():
        spec = fields.get(name)
        if (inactive or spec is None) and name in kept and kept[name] == value:
            continue
        require(spec is not None, "Unknown custom task field: " + name)
        require(_has_type(value, spec), "Custom task field has wrong type: " + name)
        require(spec["type"] != "date" or is_date(value), "Custom date field is invalid: " + name)


def validate_dependencies(task_id, blockers, graph):
    """``graph`` maps each Task of the scope to those it is blocked by."""
    wanted = {*blockers}
    require(task_id not in wanted and len(wanted) == len(blockers), "Task blockers must be unique and cannot include the task itself")
    require(wanted <= graph.keys(), "Every blocker must exist in the same owning scope")
    try:
        TopologicalSorter({**graph, task_id: wanted}).prepare()
    except CycleError:
        require(False, "Task dependencies cannot contain cycles")


def validate_parent(task_id, parent_id, parents):
    """``parents`` maps each Task of the scope to its parent or None."""
    if parent_id is None:
        return
    require(parent_id != task_id, "A Task cannot be its own parent")
    require(parent_id in parents, "The parent Task must exist in the same owning scope")
    seen = {task_id}
    while parent_id is not None:
        require(parent_id not in seen, "Task parents cannot contain a cycle")
        seen.add(parent_id)
        parent_id = parents.get(parent_id)


def normalize_snooze(value, now, current=None):
    """The time to store. The stored time ``current`` may be past, so that a repeated write changes nothing."""
    if value is None:
        return None
    require(isinstance(value, str) and value, "snoozed_until must be a timezone-aware timestamp or null")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        until = utc_text(parsed) if parsed.utcoffset() is not None else None
    except (ValueError, OverflowError):
        until = None
    require(until and (until == current or until > now), "snoozed_until must be a future timestamp with a timezone")
    return until


def snooze_view(task, now) -> dict:
    until = task.get("snoozed_until")
    return {"snoozed_until": until, "snoozed": bool(until and until > now), "snooze_generation": task.get("snooze_generation", 0)}
