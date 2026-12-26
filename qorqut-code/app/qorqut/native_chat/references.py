from __future__ import annotations

import re
from typing import Any

from qorqut_operations.records.public_ids import is_public

TYPES = TYPE_TASK, TYPE_SIGNOFF, TYPE_BROWSER, TYPE_PROJECT, TYPE_DELTA, TYPE_TAB = (
    "task", "signoff", "browser", "project", "delta", "tab")
RETIRED_TYPES = ("agent",)  # refused as input, left out of an archived presentation
VERSION = 1
MAX_MESSAGE_CHARS = 4000
MAX_REFERENCES = 8
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TAB = re.compile(UUID.pattern[:-1] + r":[0-9A-F]{32}$")
_PATTERNS = {TYPE_TASK: re.compile(r"^[^\s\x00-\x1f\x7f-\x9f]{1,200}$"), TYPE_BROWSER: re.compile(r"^[a-z][a-z0-9-]{0,62}$"),
             TYPE_TAB: TAB}
_FIELDS = {"type", "id", "project_id"}

Key = tuple[str, str, "str | None"]  # type, id, project_id


def _record_id(value: Any) -> bool:
    """A record's internal UUID, or its public id: the tool's results show an agent the public one."""
    return isinstance(value, str) and (UUID.fullmatch(value) is not None or is_public(value))


class InputError(ValueError):
    """The message is safe to show the caller."""


def _require(valid, message):
    if not valid:
        raise InputError(message)


def _matches(pattern, value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _reference(raw: Any) -> dict:
    _require(isinstance(raw, dict) and {"type", "id"} <= set(raw) <= _FIELDS,
             "Each reference is {type, id} with an optional project_id")
    kind, identity = raw["type"], raw["id"]
    project = raw.get("project_id", identity if kind == TYPE_PROJECT else None)
    _require(kind in TYPES, "Reference type must be task, signoff, browser, project, delta or tab")
    pattern = _PATTERNS.get(kind)
    _require(_record_id(identity) if pattern is None else _matches(pattern, identity),
             "A task, signoff, project or delta reference id is that record's id; a "
             "browser reference id is a managed Global browser id from browser_turn list, never an agent ID; a tab "
             "reference id is the reference printed by the browser command tab-reference")
    _require(project is None or kind not in (TYPE_DELTA, TYPE_TAB),
             "A delta or tab reference is {type, id} only; its project_id is absent or null")
    _require(project is None or _record_id(project), "project_id is the id of the record's owning project, or null for Global")
    _require(kind != TYPE_PROJECT or project == identity,
             "A project reference is {type: project, id: PROJECT_ID}; a stated project_id is that same id")
    return {"type": kind, "id": identity, "project_id": project}


def tab_parts(identity: str) -> tuple[str, str]:
    """The agent's UUID and Chrome's id of the tab."""
    agent, _, tab = identity.partition(":")
    return agent, tab


def key(reference: dict) -> Key:
    return reference["type"], reference["id"], reference["project_id"]


def normalize(message: Any, references: Any = None) -> dict:
    _require(isinstance(message, str) and message.strip(), "A message is required")
    _require(len(message) <= MAX_MESSAGE_CHARS, f"The message is at most {MAX_MESSAGE_CHARS} characters")
    references = [] if references is None else references
    _require(isinstance(references, list) and len(references) <= MAX_REFERENCES,
             f"references is a list of at most {MAX_REFERENCES} references")
    unique = {key(reference): reference for reference in map(_reference, references)}
    return {"version": VERSION, "message": message.strip(), "references": list(unique.values())}


def presentation(value: Any) -> dict | None:
    """An archived result in exactly the shape the tool returns, without references of retired types; else None."""
    if not isinstance(value, dict) or set(value) != {"version", "message", "references"} or value["version"] != VERSION:
        return None
    stored = value["references"]
    if not isinstance(stored, list) or len(stored) > MAX_REFERENCES:
        return None
    kept = [raw for raw in stored if not _retired(raw)]
    try:
        found = normalize(value["message"], kept)
    except InputError:
        return None
    return found if (found["message"], found["references"]) == (value["message"], kept) else None


def _retired(raw: Any) -> bool:
    return (isinstance(raw, dict) and set(raw) == _FIELDS and raw["type"] in RETIRED_TYPES and _record_id(raw["id"])
            and raw["project_id"] is None)


def unavailable(kind: str, identity: str, project_id: str | None) -> dict:
    return {"type": kind, "id": identity, "project_id": project_id, "label": f"Unavailable {kind}", "available": False}
