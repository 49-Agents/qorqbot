import math

from .schema import (FULL_HASH, GRAPH_KINDS, encode, ensure, identifier, matches, normalize_date, refuse, text,
                     utf8)

GENERAL = "GENERAL"
ACTION = "OPERATIONAL_ACTION"
SOURCE_BYTES = 256 * 1024
ACTION_DIGEST_PREFIX = "foundation/action-digests/"


def is_action_digest(input_mode, path):
    return input_mode == GENERAL and isinstance(path, str) and path.startswith(ACTION_DIGEST_PREFIX)


def opaque_ref(value, name):
    utf8(value, name, 256)
    return value


def pointers(values):
    ensure(isinstance(values, list), "Related-object pointers must be a list")
    result = []
    for item in values:
        ensure(isinstance(item, dict) and {"kind", "id"} <= set(item) <= {"kind", "id", "explanation"}
               and item["kind"] in GRAPH_KINDS, "A pointer requires kind node/edge, id, and optional explanation")
        entry = {"kind": item["kind"], "id": identifier(item["id"])}
        if "explanation" in item:
            entry["explanation"] = text(item["explanation"], "pointer explanation", nonempty=False)
        result.append(entry)
    return result


def tag_snapshots(values):
    ensure(isinstance(values, list), "Tags must be a list of revision snapshots")
    result = {}
    for item in values:
        ensure(isinstance(item, dict) and set(item) == {"id", "name", "project_id"},
               "A tag snapshot requires id, name, and project_id")
        tag_id, project_id = opaque_ref(item["id"], "tag id"), item["project_id"]
        utf8(item["name"], "tag name", SOURCE_BYTES)
        if project_id is not None:
            opaque_ref(project_id, "tag project_id")
        ensure(tag_id not in result, "Duplicate tag id")
        result[tag_id] = {"id": tag_id, "name": item["name"], "project_id": project_id}
    return list(result.values())


def _json_copy(value, name, limit):
    if type(value) is list:
        return [_json_copy(member, name, limit) for member in value]
    if type(value) is dict:
        result = {}
        for key, member in value.items():
            ensure(type(key) is str, f"{name} object keys must be strings")
            utf8(key, f"{name} key", limit, nonempty=False)
            result[key] = _json_copy(member, name, limit)
        return result
    ensure(value is None or type(value) in (bool, int, float, str), f"{name} may contain only JSON-compatible values")
    ensure(type(value) is not float or math.isfinite(value), f"{name} numbers must be finite JSON numbers")
    if type(value) is str:
        utf8(value, f"{name} text", limit, nonempty=False)
    return value


def _bounded_copy(value, name, limit, wrap=lambda copy: copy):
    with refuse(RecursionError, f"{name} is nested too deeply"):
        result = wrap(_json_copy(value, name, limit))
        size = len(encode(result))
    ensure(size <= limit, f"{name} exceeds the configured byte limit")
    return result


def record_context(value, limit=SOURCE_BYTES):
    if value is None:
        return None
    ensure(isinstance(value, dict) and set(value) == {"scope", "provenance"},
           "record_context requires exactly scope and provenance")
    scope = value["scope"]
    ensure(isinstance(scope, dict), "record_context scope must be an object")
    fields = {"global": {"kind"}, "project": {"kind", "project_id"}}
    kind = scope.get("kind")
    ensure(isinstance(kind, str) and set(scope) == fields.get(kind),
           "record_context scope must be {kind: 'global'} or {kind: 'project', project_id}")
    if kind == "project":
        opaque_ref(scope["project_id"], "record_context project_id")
    ensure(isinstance(value["provenance"], dict), "record_context provenance must be a JSON object")
    return _bounded_copy(value["provenance"], "record_context", limit,
                         lambda provenance: {"scope": dict(sorted(scope.items())), "provenance": provenance})


def private_context(value, limit=SOURCE_BYTES):
    if value is None:
        return None
    ensure(type(value) is dict, "private_context must be a JSON object")
    return _bounded_copy(value, "private_context", limit)


def full_commit(value, name):
    ensure(matches(FULL_HASH, value), f"{name} must be a full published commit")
    return value


def action_document(action_ref, revision_ref, action_text, related_objects, tags, limit, record_context=None):
    utf8(action_text, "Action text", limit, nonempty=False)
    optional = {"revision_ref": revision_ref, "record_context": record_context}
    with refuse(UnicodeEncodeError, "Action evidence must be valid UTF-8"):
        content = encode({"action_ref": action_ref, "text": action_text, "pointers": related_objects, "tags": tags,
                          **{name: value for name, value in optional.items() if value is not None}})
    ensure(len(content) <= limit, "Serialized action source exceeds the configured byte limit")
    return content


def handoff_note(value, limit):
    utf8(value, "Handoff note", limit, nonempty=False)
    return {"disposition": "prepared" if value else "empty", "text": value}


def _explained(value, name):
    ensure(len(text(value, name).split()) <= 150, f"{name} may have at most 150 words")


def action_associations(date, summary, associations):
    _explained(summary, "Action summary")
    ensure(isinstance(associations, list), "Associations must be a list")
    result = {}
    for item in associations:
        ensure(isinstance(item, dict) and set(item) == {"kind", "id", "explanation"} and item["kind"] in GRAPH_KINDS,
               "An association requires kind node/edge, id, and explanation")
        key = item["kind"], identifier(item["id"])
        _explained(item["explanation"], "Association explanation")
        ensure(key not in result, "Duplicate action association")
        result[key] = {**item, "citations": ["self"]}
    return {"date": normalize_date(date), "summary": summary,
            "associations": [result[key] for key in sorted(result)]}


def _window(content, offset, limit):
    """The selected slice, whether more follows, and the offset of what follows."""
    selected = content[offset:offset + limit]
    end = offset + len(selected)
    more = end < len(content)
    return selected, more, end if more else None


def page(items, offset=0, limit=20):
    selected, more, following = _window(items, offset, limit)
    return {"items": selected, "offset": offset, "limit": limit, "total": len(items), "has_more": more,
            "next_offset": following}


def collection_page(items, offset=0, limit=20):
    ensure(type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 100,
           "offset must be nonnegative and limit between 1 and 100")
    return page(items, offset, limit)


def text_page(content, offset=0, limit=16000):
    if content is None:
        return {"text": None, "offset": offset, "total_characters": 0, "has_more": False, "truncated": False,
                "next_offset": None}
    if isinstance(content, bytes):
        with refuse(UnicodeDecodeError, "This source is not model-readable UTF-8"):
            content = content.decode()
    selected, more, following = _window(content, offset, limit)
    return {"text": selected, "offset": offset, "total_characters": len(content), "has_more": more,
            "truncated": offset > 0 or more, "next_offset": following}
