from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

# (minimum, maximum, default)
HOME_LIMIT = (1, 60, 30)
HISTORY_LIMIT = (1, 25, 10)
TEXT_LIMIT = (1, 64000, 16000)
FIND_LIMIT = (1, 100, 20)
EXPAND_LIMIT = (1, 200, 50)
CHANGES_LIMIT = (1, 100, 20)
OVERVIEW_NODES = 20000
OVERVIEW_EDGES = 50000
MAX_SEARCH_WINDOW = 1000  # the most hits that the index returns for a query

# The engine's own type marker on the owner's record, not a fact about the owner.
PERSONAL_HIDDEN = frozenset({"basic_entity_type"})

_STRING = {"type": "string"}
_NULLABLE = {"type": ["string", "null"]}
_FLAG = {"type": "boolean"}
_COUNT = {"type": "integer", "minimum": 0}
_POSITIVE = {"type": "integer", "minimum": 1}
_NULL = {"type": "null"}
_COMMIT = {"type": "string", "pattern": "^([0-9a-f]{40}|[0-9a-f]{64})$"}
_ID = {"type": "string", "pattern": "^[a-z0-9]{5}$"}
_MODE = {"enum": ["GENERAL", "OPERATIONAL_ACTION"]}
_OPERATION = {"enum": ["add", "edit", "remove"]}
_DIRECTION = {"enum": ["out", "in", "both"]}
_GRAPH_KIND = {"enum": ["node", "edge"]}
_KIND = {"enum": ["node", "edge", "note", "source"]}
_MEMBER = {"type": ["string", "number", "boolean"]}


def _list(items, **bounds):
    return {"type": "array", "items": items, **bounds}


def _bounded(items, **bounds):
    return {"type": "array", **bounds, "items": items}


def _object(properties, required=None):
    return {"type": "object", "properties": properties, "required": sorted(properties if required is None else required),
            "additionalProperties": False}


def _reference(kinds):
    return {"type": "string", "pattern": f"^{kinds}:[a-z0-9]{{5}}$"}


def _head(kind):
    return {"kind": {"const": kind}, "id": _ID, "ref": _reference(kind)}


def _ref(name):
    return {"$ref": f"#/$defs/{name}"}


def _or_null(schema):
    return {"oneOf": [_NULL, schema]}


def _limit(bounds, **described):
    low, high, default = bounds
    return {"type": "integer", "minimum": low, "maximum": high, "default": default, **described}


def _described(key):
    return {"description": instruction_text(key)}


# Properties of the requests; the operations close them to objects.
_CURSOR = {"type": "string", "minLength": 1, "maxLength": 1024}
_ANY_REF = {"type": "string", "pattern": "^((node|edge|note|source):)?[a-z0-9]{5}$"}
HOME_INPUT = {"limit": _limit(HOME_LIMIT, **_described("schemas-nodes-per-page-most-connected-first")), "cursor": _CURSOR}
OBJECT_INPUT = {
    "ref": {**_ANY_REF, **_described("schemas-node-id-edge-id-note-id-source-id")},
    "history_limit": _limit(HISTORY_LIMIT), "history_cursor": _CURSOR,
    "text_limit": _limit(TEXT_LIMIT, **_described("schemas-characters-of-a-source-s-committed-text-per")),
    "text_cursor": _CURSOR}
FIND_INPUT = {
    "query": {"type": "string", "maxLength": 2000, "default": ""}, "kind": _KIND,
    "attributes": {"type": "object", "additionalProperties": _list(_MEMBER, minItems=1)},
    "limit": _limit(FIND_LIMIT), "cursor": _CURSOR}
EXPAND_INPUT = {
    "ref": {"type": "string", "pattern": "^((node|edge|source):)?[a-z0-9]{5}$",
            **_described("schemas-a-node-reference")},
    "depth": _limit((1, 3, 1)), "direction": {**_DIRECTION, "default": "both"}, "limit": _limit(EXPAND_LIMIT),
    "cursor": _CURSOR}
OVERVIEW_INPUT = {}
CHANGES_INPUT = {"ref": _ANY_REF, "limit": _limit(CHANGES_LIMIT), "cursor": _CURSOR}
PERSONAL_INPUT = {"fields": _list({"type": "string", "minLength": 1, "maxLength": 200}, maxItems=50,
                                  **_described("schemas-only-these-fields-of-the-owner-s-record"))}

_ATTRIBUTES = {"type": "object", "additionalProperties": _list(_MEMBER)}
_COMMITS = _list(_COMMIT)
_CONTENT = {"summary": _STRING, "attributes": _ATTRIBUTES}
_COMPACT = {**_CONTENT, "truncated": _FLAG}
_BRIEF = {"summary": _NULLABLE, "truncated": _FLAG}
_ENDS = {"from": _ref("endpoint"), "to": _ref("endpoint")}
_SOURCE = {"id": _ID, "ref": _reference("source"), "title": _STRING, "source_kind": _STRING, "origin": _STRING,
           "origin_ref": _NULLABLE, "created_at": _NULLABLE}
_SOURCE_STATE = {"kind": {"const": "source"}, **_SOURCE, "input_mode": _MODE}
_EVENT = {"event_id": _ID, "commit": _COMMIT, "recorded_at": _STRING, "input_mode": _MODE}
_CHANGE = {**_EVENT, "operation": _OPERATION}
_RELATIONSHIPS = {"relationship_count": _COUNT, "relationships": _list(_ref("relationship")),
                  "relationships_truncated": _FLAG}
_SUBJECT = {"kind": _GRAPH_KIND, "id": _ID, "ref": _reference("(node|edge)")}


def _counted(items):
    return _object({"count": _COUNT, "items": _list(items), "truncated": _FLAG})


DEFINITIONS = {
    "endpoint": _object({**_head("node"), **_BRIEF}),
    "node": _object({**_head("node"), **_COMPACT}),
    "relationship": _object({**_head("edge"), **_COMPACT, **_ENDS, "direction": {"enum": ["out", "in", "self"]},
                             "depth": _POSITIVE}, {**_head("edge"), **_COMPACT, **_ENDS}),
    "note": _object({**_head("note"), "text": _STRING, "truncated": _FLAG, "subject_count": _COUNT}),
    "source_summary": _object(_SOURCE),
    "source": _object({**_SOURCE_STATE, "withdrawn": _FLAG, "excerpt": _NULLABLE, "truncated": _FLAG}),
    "home_node": _object({**_head("node"), **_COMPACT, **_RELATIONSHIPS}),
    "node_record": _object({**_head("node"), **_CONTENT}),
    "edge_record": _object({**_head("edge"), **_CONTENT, **_ENDS}),
    "note_record": _object({**_head("note"), "text": _STRING}),
    "subject": _object({**_SUBJECT, "status": {"enum": ["current", "removed"]}, **_BRIEF}),
    "subjects": _counted(_ref("subject")),
    "source_record": _object({**_SOURCE_STATE, "operation": _OPERATION, "withdrawn": _FLAG}),
    "evidence": _object({"commit": _COMMIT, **_EVENT, "source": _ref("source_summary")}),
    "support": _counted(_ref("evidence")),
    "supports": _counted({"oneOf": [_ref("node"), _ref("relationship"), _ref("note")]}),
    "stored_graph": {**_object({"kind": _GRAPH_KIND, "id": _ID, "ref": _STRING, **_CONTENT, "from_id": _ID, "to_id": _ID}),
                     "required": ["kind", "id", "ref", "summary", "attributes"]},
    "stored_note": _object({**_head("note"), "text": _STRING, "objects": _list(_object(_SUBJECT))}),
    "stored": {"oneOf": [_NULL, _ref("stored_graph"), _ref("stored_note")]},
    "development": _object({"date": {"type": ["string", "integer"]}, "description": _STRING, "citations": _COMMITS}),
    "history_entry": _object({
        **_CHANGE, "explanation": _STRING, "citations": _COMMITS, "support_after": _COMMITS,
        "developments": _list(_ref("development")), "source": _ref("source_summary"), "before": _ref("stored"),
        "after": _ref("stored")}),
    "source_history_entry": _object({**_CHANGE, "change_count": _COUNT}),
    "page": _object({"limit": _POSITIVE, "returned": _COUNT, "has_more": _FLAG, "next_cursor": _NULLABLE,
                     "window_exhausted": _FLAG}, ("limit", "returned", "has_more", "next_cursor")),
    "change_event": _object({
        **_CHANGE, "submitted_by": _STRING, "source": _object({**_SOURCE, "path": _STRING}),
        "changes": _list(_object({"kind": {"enum": ["node", "edge", "note"]}, "id": _ID, "ref": _STRING,
                                  "operation": _OPERATION, "explanation": _STRING, "citations": _COMMITS})),
        "change_count": _COUNT, "changes_truncated": _FLAG, "handoff_disposition": {"enum": ["prepared", "empty", None]},
        "action": _or_null(_object({
            "action_ref": _STRING, "revision_ref": _NULLABLE,
            "tags": _list(_object({"id": _STRING, "name": _STRING, "project_id": _NULLABLE}))}))}),
    "overview_node": _object({"id": _ID, "name": _STRING, "type": _STRING, "degree": _COUNT}),
    "overview_edge": _object({"id": _ID, "from": _ID, "to": _ID, "name": _STRING, "tag": _STRING}),
    "unavailable": _object({"status": {"enum": ["not_initialized", "unavailable"]}, "revision": _NULL,
                            "reason": _object({"code": _STRING, "message": _STRING})}),
}


def _ready(properties, **optional):
    # Unlike in ``_object``, ``required`` keeps the order of the properties.
    required = {"status": {"const": "ready"}, "revision": _COMMIT, **properties}
    return {"properties": {**required, **optional}, "required": list(required), "additionalProperties": False,
            "type": "object"}


def _output(*ready):
    return {"$defs": DEFINITIONS, "oneOf": [*ready, _ref("unavailable")]}


def _history(entry):
    return {**_object({"total": _COUNT, "items": _list(_ref(entry)), "page": _ref("page")}),
            "required": ["total", "items", "page"]}


_CHANGED = {"support": _ref("support"), "history": _history("history_entry")}
_PAGE = {"page": _ref("page")}
HOME_OUTPUT = _output(_ready({
    "empty": _FLAG, "totals": _object(dict.fromkeys(("nodes", "edges", "sources", "events"), _COUNT)),
    "personal_context": _or_null(_object({"ref": _reference("node"), **_CONTENT})),
    "nodes": _list(_ref("home_node")), **_PAGE}))
OBJECT_OUTPUT = _output(
    _ready({"object": _ref("node_record"), **_RELATIONSHIPS, **_CHANGED}),
    _ready({"object": _ref("edge_record"), **_CHANGED}),
    _ready({"object": _ref("note_record"), "subjects": _ref("subjects"), **_CHANGED}),
    _ready({"object": _ref("source_record"), "content": _or_null(_object({
        "text": _STRING, "offset": _COUNT, "limit": _POSITIVE, "total_characters": _COUNT, "has_more": _FLAG,
        "next_cursor": _NULLABLE})), "supports": _ref("supports"), "history": _history("source_history_entry")}))
FIND_OUTPUT = _output(_ready(
    {"query": _STRING, "match": {"enum": ["all_words", "any_word", "browse"]},
     "items": _list({"oneOf": [_ref("node"), _ref("relationship"), _ref("note"), _ref("source")]}), **_PAGE},
    near_spellings=_object({"note": _STRING, "words": _bounded(_object({
        "asked": _STRING, "written": _STRING,
        "in": _bounded(_object({"ref": _reference("(node|note|source)"), "title": _STRING}), minItems=1)}), minItems=1)}),
    left_out=_bounded(_object({"why": {"enum": ["kind", "attributes"]}, "matches": _POSITIVE,
                            "with": _object({"kind": _KIND, "attributes": _object({})}, ())}), minItems=1)))
EXPAND_OUTPUT = _output(_ready({
    "origin": _ref("node"), "depth": {**_POSITIVE, "maximum": 3}, "direction": _DIRECTION, "total": _COUNT,
    "relationships": _list(_ref("relationship")), **_PAGE}))
OVERVIEW_OUTPUT = _output(_ready({
    "totals": _object({"nodes": _COUNT, "edges": _COUNT}), "truncated": _FLAG,
    "nodes": _bounded(_ref("overview_node"), maxItems=OVERVIEW_NODES),
    "edges": _bounded(_ref("overview_edge"), maxItems=OVERVIEW_EDGES)}))
CHANGES_OUTPUT = _output(_ready({"total": _COUNT, "items": _list(_ref("change_event")), **_PAGE}))
PERSONAL_OUTPUT = _output(_ready({
    "ref": _or_null(_reference("node")), "summary": _STRING, "facts": _ATTRIBUTES, "fields": _list(_STRING),
    "missing": _list(_STRING)}))
