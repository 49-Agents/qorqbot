"""JSON Schemas for authored files, plus schema-checking helpers.

``MANIFEST_SCHEMA``, ``TOOL_DEFINITION_SCHEMA`` and ``WORKFLOW_SCHEMA`` describe
the files authors write. They are documented in docs/FILE-FORMATS.md.
"""

from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from .util import ID_PATTERN, REF_PATTERN, canonical_json, load_cache_enabled, sha256_hex

ENTRY_KINDS = ("skill", "instruction", "preference", "workflow", "tool", "template")
TEXT_REF_KINDS = ("instruction", "skill", "preference", "template")
ACQUISITION_MODES = ("default", "ask_before_start", "ask_at_step", "confirm_default", "derive")
ALIAS_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
SESSION_MODES = ("current", "fresh")
RUN_ADD_LIMIT = 8000
# What finishes a step besides the worker's word, and the one field that names the check's target. The host kinds and
# their limits are the Task plans' own; ``tool`` is the verifier of a saved workflow. A ``file`` check names its target
# as a path or as a registered note's ``document_id``, never both.
CHECK_KINDS = {"tool": "tool", "review": None, "signoff": "signoff_id", "task": "task_id", "file": "path"}
CHECK_TARGET_LIMITS = {"signoff_id": 100, "task_id": 100, "path": 1000, "document_id": 100}
NOTIFY_TAGS = ("start", "done", "both")
CONTEXT_LIMIT = 8
# The moments of a step's life a hook may name, and what a hook may do.
STEP_EVENTS = ("started", "done", "submitted", "approved", "returned", "skipped")
HOOK_RECIPIENTS = ("coordinator", "agent", "starter")
HOOK_ACTION_LIMIT = 5
HOOK_TEXT_LIMIT = 4000

_ID = {"type": "string", "pattern": ID_PATTERN}
_REF = {"type": "string", "pattern": REF_PATTERN}
_TEXT = {"type": "string", "minLength": 1}
_STRINGS = {"type": "array", "items": _TEXT, "uniqueItems": True, "maxItems": 200}
_JSON_SCHEMA = {"type": ["object", "boolean"]}

_CHECK_TARGETS = {"tool": _REF,
                  **{name: {"type": "string", "minLength": 1, "maxLength": limit}
                     for name, limit in CHECK_TARGET_LIMITS.items()}}
# A ``file`` check names its target as a path or as a registered note's document_id, never both; every other kind
# allows exactly its own target field.
_FILE_TARGETS = ("path", "document_id")
STEP_CHECK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind"],
    "properties": {"kind": {"enum": list(CHECK_KINDS)}, **_CHECK_TARGETS},
    # A kind takes its own target field and no other; a tool check must name its tool.
    "allOf": [{"if": {"required": ["kind"], "properties": {"kind": {"const": kind}}},
               "then": ({"properties": {name: False for name in _CHECK_TARGETS if name not in _FILE_TARGETS},
                         "anyOf": [{"not": {"required": ["path"]}}, {"not": {"required": ["document_id"]}}]} if kind == "file" else
                        {"properties": {name: False for name in _CHECK_TARGETS if name != own},
                         **({"required": [own]} if kind == "tool" else {})})}
              for kind, own in CHECK_KINDS.items()],
}
STEP_NOTIFY_SCHEMA: dict[str, Any] = {"enum": list(NOTIFY_TAGS)}
STEP_CONTEXT_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": CONTEXT_LIMIT,
    "items": {"type": "object", "additionalProperties": False, "minProperties": 1, "maxProperties": 1,
              "properties": {"ref": _REF, "from_step": _ID, "tool": _REF}},
}
STEP_HOOKS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {event: {
        "type": "array", "minItems": 1, "maxItems": HOOK_ACTION_LIMIT,
        "items": {"type": "object", "additionalProperties": False, "minProperties": 1, "maxProperties": 1,
                  "properties": {"text": {"type": "string", "minLength": 1, "maxLength": HOOK_TEXT_LIMIT},
                                 "text_ref": _REF, "tool": _REF, "notify": {"enum": list(HOOK_RECIPIENTS)}}},
    } for event in STEP_EVENTS},
}
# The step fields that saved workflows and plan runs share.
STEP_FIELD_SCHEMAS: dict[str, Any] = {"check": STEP_CHECK_SCHEMA, "notify": STEP_NOTIFY_SCHEMA,
                                      "context": STEP_CONTEXT_SCHEMA, "hooks": STEP_HOOKS_SCHEMA}

MANIFEST_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "agentic.yaml",
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "id", "name", "description", "entries"],
    "properties": {
        "schema_version": {"const": 1},
        "id": _ID,
        "name": _TEXT,
        "description": {"type": "string"},
        "source": {"type": "object"},
        "native": {"type": "object"},
        "entries": {"type": "array", "items": {"$ref": "#/$defs/entry"}},
    },
    "$defs": {
        "entry": {
            "type": "object",
            "additionalProperties": False,
            "required": ["id", "kind", "description", "when_to_use", "path"],
            "properties": {
                "id": _ID,
                "kind": {"enum": list(ENTRY_KINDS)},
                "description": _TEXT,
                "when_to_use": _TEXT,
                "path": _TEXT,
                "requires": {"type": "array", "items": _REF, "uniqueItems": True},
                "applicability": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"work_types": _STRINGS, "project_ids": _STRINGS},
                },
                "native": {"type": "object"},
            },
        }
    },
}

TOOL_DEFINITION_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "tool definition",
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "runtime", "code", "input_schema", "output_schema"],
    "properties": {
        "schema_version": {"const": 1},
        "description": {"type": "string"},
        "runtime": {"type": "string", "pattern": ALIAS_PATTERN},
        "code": _TEXT,
        "resources": {"type": "array", "items": _TEXT, "uniqueItems": True, "maxItems": 200},
        "input_schema": _JSON_SCHEMA,
        "output_schema": _JSON_SCHEMA,
        "limits": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600},
                "max_output_bytes": {"type": "integer", "minimum": 1, "maximum": 67108864},
                "max_stderr_bytes": {"type": "integer", "minimum": 0, "maximum": 1048576},
            },
        },
        "tests": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "input", "expect"],
                "properties": {
                    "name": _TEXT,
                    "input": {},
                    "expect": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["status"],
                        "properties": {
                            "status": {"enum": ["succeeded", "failed", "rejected"]},
                            "output": {},
                            "failure_code": {"type": "string"},
                            "error_code": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
}

DEFAULT_TOOL_LIMITS = {"timeout_seconds": 30, "max_output_bytes": 1048576, "max_stderr_bytes": 16384}

WORKFLOW_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "workflow definition",
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "id", "description", "steps"],
    "properties": {
        "schema_version": {"const": 1},
        "id": _ID,
        "description": _TEXT,
        "run": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"enum": list(SESSION_MODES)},
                "add": {"type": "string", "minLength": 1, "maxLength": RUN_ADD_LIMIT},
                "add_ref": _REF,
            },
            "not": {"required": ["add", "add_ref"]},
        },
        "output": {
            "type": "object",
            "additionalProperties": False,
            "required": ["schema"],
            "properties": {"schema": _JSON_SCHEMA, "description": _TEXT},
        },
        "arguments": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "schema", "prompt", "acquisition"],
                "properties": {
                    "name": _ID,
                    "schema": _JSON_SCHEMA,
                    "default": {},
                    "prompt": _TEXT,
                    "step": _ID,
                    "acquisition": {"enum": list(ACQUISITION_MODES)},
                },
            },
        },
        "steps": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id"],
                "properties": {
                    "id": _ID,
                    "instructions": _TEXT,
                    "instruction_ref": _REF,
                    "depends_on": {"type": "array", "items": _ID, "uniqueItems": True},
                    "verifier": _REF,
                    **STEP_FIELD_SCHEMAS,
                },
                "oneOf": [{"required": ["instructions"]}, {"required": ["instruction_ref"]}],
            },
        },
    },
}


def _format_path(error: Any) -> str:
    parts = [str(part) for part in error.absolute_path]
    return "/" + "/".join(parts) if parts else "(root)"


def schema_issues(instance: Any, schema: dict[str, Any], *, limit: int = 20) -> list[str]:
    """Return human-readable violations of ``schema`` (empty when valid)."""
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(instance), key=lambda e: (list(map(str, e.absolute_path)), e.message))
    return [f"{_format_path(error)}: {error.message}" for error in errors[:limit]]


# Embedded schemas that already passed ``check_embedded_schema``, most recently used first. Only
# successes are kept: an invalid schema is checked, and refused, every time. The key is a digest of
# the schema's canonical JSON, never its identity, so the same embedded schema in two catalog parses
# is checked once per process. ``QORQUT_DISABLE_LOAD_CACHE=1`` turns it off.
EMBEDDED_SCHEMA_CACHE_LIMIT = 512
_CHECKED_EMBEDDED: OrderedDict[str, None] = OrderedDict()
_CHECKED_EMBEDDED_LOCK = threading.Lock()
_CHECKED_EMBEDDED_PID = os.getpid()


def _reset_embedded_after_fork() -> None:
    # A fork may inherit the lock held by a thread that no longer exists. Replace it before
    # acquiring it, as well as discarding the checks (see ``catalog_api.CatalogReader``).
    global _CHECKED_EMBEDDED_LOCK, _CHECKED_EMBEDDED, _CHECKED_EMBEDDED_PID
    if _CHECKED_EMBEDDED_PID != os.getpid():
        _CHECKED_EMBEDDED_LOCK = threading.Lock()
        _CHECKED_EMBEDDED = OrderedDict()
        _CHECKED_EMBEDDED_PID = os.getpid()


def check_embedded_schema(schema: Any) -> str | None:
    """Return a problem with a user-supplied JSON Schema, or ``None``.

    Besides metaschema validity, remote references are refused: only in-document
    ``#...`` references are allowed so validation never reaches the network.
    Both are pure functions of the schema's content, so a schema whose canonical
    JSON was already checked clean is accepted without re-checking. Only a value
    that is exactly its own canonical JSON is keyed: a tuple, for instance, has the
    same canonical text as the list it turns into, yet the two do not check alike,
    so such a value is checked again each time, exactly as before.
    """
    key = None
    if load_cache_enabled():
        try:
            canonical = canonical_json(schema)
            if json.loads(canonical) == schema:  # the cache stands for this very value, not just its JSON text
                key = sha256_hex(canonical.encode("utf-8"))
        except (TypeError, ValueError):
            key = None  # not a plain JSON value; check it, uncached, exactly as before
    if key is not None:
        _reset_embedded_after_fork()
        with _CHECKED_EMBEDDED_LOCK:
            if key in _CHECKED_EMBEDDED:
                _CHECKED_EMBEDDED.move_to_end(key)
                return None
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        return exc.message
    problem = _find_remote_ref(schema)
    if key is not None and problem is None:
        _reset_embedded_after_fork()
        with _CHECKED_EMBEDDED_LOCK:
            _CHECKED_EMBEDDED[key] = None
            _CHECKED_EMBEDDED.move_to_end(key)
            while len(_CHECKED_EMBEDDED) > EMBEDDED_SCHEMA_CACHE_LIMIT:
                _CHECKED_EMBEDDED.popitem(last=False)
    return problem


def _find_remote_ref(node: Any) -> str | None:
    if isinstance(node, dict):
        for key in ("$ref", "$dynamicRef", "$recursiveRef"):
            value = node.get(key)
            if isinstance(value, str) and not value.startswith("#"):
                return f"{key} {value!r} is not an in-document reference"
        for value in node.values():
            found = _find_remote_ref(value)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_remote_ref(value)
            if found:
                return found
    return None


def validate_instance(instance: Any, schema: Any, *, limit: int = 20) -> list[str]:
    """Validate ``instance`` against a user-supplied (already checked) schema."""
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(instance), key=lambda e: (list(map(str, e.absolute_path)), e.message))
    return [f"{_format_path(error)}: {error.message}" for error in errors[:limit]]
