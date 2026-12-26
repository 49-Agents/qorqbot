from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from .util import ID_PATTERN, REF_PATTERN, canonical_json, json_digest, load_cache_enabled, remember

ENTRY_KINDS = ("skill", "instruction", "preference", "workflow", "tool", "template")
TEXT_REF_KINDS = ("instruction", "skill", "preference", "template")
ACQUISITION_MODES = ("default", "ask_before_start", "ask_at_step", "confirm_default", "derive")
DEFAULT_TOOL_LIMITS = {"timeout_seconds": 30, "max_output_bytes": 1048576, "max_stderr_bytes": 16384}


def _object(properties, *required, **more):
    if required:
        more["required"] = list(required)
    return {"type": "object", "additionalProperties": False, "properties": properties, **more}


def _one_of(**properties):
    return _object(properties, minProperties=1, maxProperties=1)


def _list(items, **more):
    return {"type": "array", "items": items, **more}


def _text(limit):
    return {**_TEXT, "maxLength": limit}


def _file(title, properties, *required, **more):
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "title": title,
            **_object({"schema_version": {"const": 1}, **properties}, "schema_version", *required, **more)}


_ID = {"type": "string", "pattern": ID_PATTERN}
_REF = {"type": "string", "pattern": REF_PATTERN}
_TEXT = {"type": "string", "minLength": 1}
_ANY_TEXT = {"type": "string"}
_ANY_OBJECT = {"type": "object"}
_STRINGS = _list(_TEXT, uniqueItems=True, maxItems=200)
_JSON_SCHEMA = {"type": ["object", "boolean"]}

_CHECK_TARGETS = {"tool": _REF, "signoff_id": _text(100), "task_id": _text(100), "path": _text(1000),
                  "document_id": _text(100)}


def _check_rule(kind, *targets):
    """A kind of check takes at most one of its own targets and no other; only a tool check must name one."""
    then: dict[str, Any] = {"properties": {name: False for name in _CHECK_TARGETS if name not in targets}}
    if kind == "tool":
        then["required"] = [kind]
    if len(targets) > 1:
        then["anyOf"] = [{"not": {"required": [name]}} for name in targets]
    return {"if": {"required": ["kind"], "properties": {"kind": {"const": kind}}}, "then": then}


STEP_CHECK_SCHEMA: dict[str, Any] = _object(
    {"kind": {"enum": ["tool", "review", "signoff", "task", "file"]}, **_CHECK_TARGETS}, "kind",
    allOf=[_check_rule("tool", "tool"), _check_rule("review"), _check_rule("signoff", "signoff_id"),
           _check_rule("task", "task_id"), _check_rule("file", "path", "document_id")])
STEP_NOTIFY_SCHEMA: dict[str, Any] = {"enum": ["start", "done", "both"]}
STEP_CONTEXT_SCHEMA: dict[str, Any] = _list(_one_of(ref=_REF, from_step=_ID, tool=_REF), minItems=1, maxItems=8)
STEP_HOOKS_SCHEMA: dict[str, Any] = _object({
    event: _list(_one_of(text=_text(4000), text_ref=_REF, tool=_REF, notify={"enum": ["coordinator", "agent", "starter"]}),
                 minItems=1, maxItems=5)
    for event in ("started", "done", "submitted", "approved", "returned", "skipped")})

MANIFEST_SCHEMA: dict[str, Any] = _file("agentic.yaml", {
    "id": _ID,
    "name": _TEXT,
    "description": _ANY_TEXT,
    "source": _ANY_OBJECT,
    "native": _ANY_OBJECT,
    "entries": _list({"$ref": "#/$defs/entry"}),
}, "id", "name", "description", "entries", **{"$defs": {"entry": _object({
    "id": _ID,
    "kind": {"enum": list(ENTRY_KINDS)},
    "description": _TEXT,
    "when_to_use": _TEXT,
    "path": _TEXT,
    "requires": _list(_REF, uniqueItems=True),
    "applicability": _object({"work_types": _STRINGS, "project_ids": _STRINGS}),
    "native": _ANY_OBJECT,
}, "id", "kind", "description", "when_to_use", "path")}})

TOOL_DEFINITION_SCHEMA: dict[str, Any] = _file("tool definition", {
    "description": _ANY_TEXT,
    "runtime": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"},
    "code": _TEXT,
    "resources": _STRINGS,
    "input_schema": _JSON_SCHEMA,
    "output_schema": _JSON_SCHEMA,
    "limits": _object({
        "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600},
        "max_output_bytes": {"type": "integer", "minimum": 1, "maximum": 67108864},
        "max_stderr_bytes": {"type": "integer", "minimum": 0, "maximum": 1048576},
    }),
    "tests": _list(_object({"name": _TEXT, "input": {}, "expect": _object({
        "status": {"enum": ["succeeded", "failed", "rejected"]},
        "output": {},
        "failure_code": _ANY_TEXT,
        "error_code": _ANY_TEXT,
    }, "status")}, "name", "input", "expect")),
}, "runtime", "code", "input_schema", "output_schema")

WORKFLOW_SCHEMA: dict[str, Any] = _file("workflow definition", {
    "id": _ID,
    "description": _TEXT,
    "run": _object({"session": {"enum": ["current", "fresh"]}, "add": _text(8000), "add_ref": _REF},
                   **{"not": {"required": ["add", "add_ref"]}}),
    "output": _object({"schema": _JSON_SCHEMA, "description": _TEXT}, "schema"),
    "arguments": _list(_object({
        "name": _ID,
        "schema": _JSON_SCHEMA,
        "default": {},
        "prompt": _TEXT,
        "step": _ID,
        "acquisition": {"enum": list(ACQUISITION_MODES)},
    }, "name", "schema", "prompt", "acquisition")),
    "steps": _list(_object({
        "id": _ID,
        "instructions": _TEXT,
        "instruction_ref": _REF,
        "depends_on": _list(_ID, uniqueItems=True),
        "verifier": _REF,
        "check": STEP_CHECK_SCHEMA,
        "notify": STEP_NOTIFY_SCHEMA,
        "context": STEP_CONTEXT_SCHEMA,
        "hooks": STEP_HOOKS_SCHEMA,
    }, "id", oneOf=[{"required": ["instructions"]}, {"required": ["instruction_ref"]}]), minItems=1),
}, "id", "description", "steps")


def validate_instance(instance: Any, schema: Any, *, limit: int = 20) -> list[str]:
    found = sorted((list(map(str, error.absolute_path)), error.message)
                   for error in Draft202012Validator(schema).iter_errors(instance))
    return [f"{'/' + '/'.join(path) if path else '(root)'}: {message}" for path, message in found[:limit]]


def schema_issues(instance: Any, schema: dict[str, Any], *, limit: int = 20) -> list[str]:
    return validate_instance(instance, schema, limit=limit)


# Digests of the embedded schemas found usable; an unusable one is checked every time.
_CHECKED_EMBEDDED: OrderedDict[str, bool] = OrderedDict()
_CHECKED_EMBEDDED_LOCK = threading.Lock()
_CHECKED_EMBEDDED_PID = os.getpid()


def check_embedded_schema(schema: Any) -> str | None:
    key = None
    if load_cache_enabled():
        try:
            # A tuple has the JSON text of a list but does not check like one, so only plain JSON values have a key.
            key = json_digest(schema) if json.loads(canonical_json(schema)) == schema else None
        except (TypeError, ValueError):
            pass
    cache = globals(), "_CHECKED_EMBEDDED", 512, key
    if key and remember(*cache):
        return None
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        return exc.message
    problem = _remote_reference(schema)
    if key and not problem:
        remember(*cache, True)
    return problem


def _remote_reference(node):
    if isinstance(node, dict):
        for key in ("$ref", "$dynamicRef", "$recursiveRef"):
            if isinstance(node.get(key), str) and not node[key].startswith("#"):
                return f"{key} {node[key]!r} is not an in-document reference"
        node = list(node.values())
    return next(filter(None, map(_remote_reference, node)), None) if isinstance(node, list) else None
