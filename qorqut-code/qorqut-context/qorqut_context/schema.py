from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import PurePosixPath
import re

GRAPH_KINDS = ("node", "edge")
RECORD_KINDS = (*GRAPH_KINDS, "note")
FULL_HASH = "[0-9a-f]{40}|[0-9a-f]{64}"


class ContextError(Exception):
    pass


class Conflict(ContextError):
    pass


def ensure(condition, message, error=ContextError):
    if not condition:
        raise error(message)


@contextmanager
def refuse(caught, message, error=ContextError):
    """Raise ``error(message)`` in place of a ``caught`` exception."""
    try:
        yield
    except caught as cause:
        raise error(message) from cause


def encode(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def sha256(content):
    return None if content is None else hashlib.sha256(content).hexdigest()


def digest(value):
    return sha256(encode(value))


def _not_json(constant):
    raise ValueError(constant)


def strict_json(data):
    """``json.loads`` without NaN and the infinities."""
    return json.loads(data, parse_constant=_not_json)


def pick(value, *names):
    """Those of the named members that are present."""
    return {name: value[name] for name in names if name in value}


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def identifier(value):
    ensure(matches("[a-z0-9]{5}", value), "Context IDs must have five lowercase letters/digits")
    return value


def text(value, name, *, nonempty=True):
    ensure(isinstance(value, str) and (value.strip() or not nonempty),
           f"{name} must be {'nonempty ' if nonempty else ''}text")
    return value


def utf8(value, name, limit=None, *, nonempty=True):
    text(value, name, nonempty=nonempty)
    with refuse(UnicodeEncodeError, f"{name} must be valid UTF-8"):
        content = value.encode()
    ensure(limit is None or len(content) <= limit, f"{name} exceeds the configured byte limit")
    return content


def value_key(value):
    """Tells ``True`` from ``1`` and ``1`` from ``1.0``, which Python holds equal."""
    return f"{type(value).__name__}:{json.dumps(value, ensure_ascii=False, allow_nan=False)}"


def attributes(values, *, node=False):
    ensure(isinstance(values, dict), "attributes must be an object of lists")
    result = {}
    for name, members in values.items():
        text(name, "attribute name")
        ensure(isinstance(members, list), f"{name} must be a list")
        distinct = {}
        for value in members:
            ensure(type(value) in (str, int, float, bool), "Attribute members must be text, numbers, or booleans")
            ensure(type(value) is not float or math.isfinite(value), "Numbers must be finite JSON numbers")
            distinct.setdefault(value_key(value), value)
        if distinct:
            result[name] = list(distinct.values())
    if node:
        types = result.get("basic_entity_type")
        ensure(types and all(isinstance(value, str) and value.strip() for value in types),
               "basic_entity_type requires nonempty category strings")
    return result


def extend_catalog(catalog, record):
    """Add the categorical (text or boolean) attribute members of a normalized record to its kind's catalog."""
    for name, members in record["attributes"].items():
        known = catalog.setdefault(name, [])
        keys = set(map(value_key, known))
        known += [value for value in members if type(value) in (str, bool) and value_key(value) not in keys]


def object_record(kind, value):
    ensure(kind in GRAPH_KINDS and isinstance(value, dict), "Expected a node or edge record")
    ends = ("from_id", "to_id") if kind == "edge" else ()
    fields = {"id", "summary", "attributes", *ends}
    ensure(set(value) == fields, f"{kind} fields must be {sorted(fields)}")
    return {"id": identifier(value["id"]), "summary": text(value["summary"], "summary", nonempty=False),
            "attributes": attributes(value["attributes"], node=kind == "node"),
            **{end: identifier(value[end]) for end in ends}}


def links(values, kinds, not_a_list, malformed):
    """The distinct ``{kind, id}`` references in order of first appearance."""
    ensure(isinstance(values, list), not_a_list)
    result = {}
    for item in values:
        ensure(isinstance(item, dict) and set(item) == {"kind", "id"} and item["kind"] in kinds, malformed)
        result[item["kind"], identifier(item["id"])] = {"kind": item["kind"], "id": item["id"]}
    return list(result.values())


def note_record(value, limit=None):
    ensure(isinstance(value, dict) and set(value) == {"id", "text", "objects"},
           "note fields must be ['id', 'objects', 'text']")
    utf8(value["text"], "note text", limit)
    return {"id": identifier(value["id"]), "text": value["text"],
            "objects": links(value["objects"], GRAPH_KINDS, "A note's objects must be a list of node/edge references",
                             "A note link requires exactly kind node/edge and id")}


def checked_record(kind, value, limit=None):
    """A normalized record of any kind; ``limit`` bounds the bytes of a note's text."""
    return note_record(value, limit) if kind == "note" else object_record(kind, value)


def links_to(references, kind, object_id):
    return any(item["kind"] == kind and item["id"] == object_id for item in references)


def link_states(note, objects):
    return [{**link, "status": "current" if link["id"] in objects[link["kind"]] else "removed"}
            for link in note["objects"]]


def record_path(kind, record_id):
    ensure(kind in RECORD_KINDS, "Record kind must be node, edge, or note")
    return f"{'notes' if kind == 'note' else f'graph/{kind}s'}/{identifier(record_id)}.json"


def normalize_date(value, *, unknown: bool = True):
    """UTC ISO text ending in Z, or 0 for an unknown date."""
    if unknown and type(value) is int and value == 0:
        return 0
    ensure(isinstance(value, str), "A date must be ISO text, or 0 for an unknown development")
    with refuse((ValueError, OverflowError), f"Invalid date: {value}"):
        calendar = re.fullmatch(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", value)
        if calendar:
            moment = datetime(*(int(part or 1) for part in calendar.groups()))
        else:
            # fromisoformat also takes notations that are not accepted here, such as week dates.
            ensure(re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}", value), "Expected ISO calendar/time notation", ValueError)
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def source_path(path):
    parts = text(path, "source path").split("/")
    ensure(len(parts) > 1 and parts[0] == "foundation" and not {"", ".", "..", ".git"} & set(parts)
           and not set("\\\0") & set(path) and PurePosixPath(path).suffix.lower() in (".md", ".txt"),
           "Source paths must stay under foundation/ and end in .md or .txt")
    return path


def metadata(value):
    ensure(isinstance(value, dict), "source metadata must be an object")
    required = ("kind", "title", "origin")
    ensure(set(required) <= set(value) <= {*required, "origin_ref", "created_at"},
           "Metadata requires kind/title/origin and optional origin_ref/created_at")
    return {name: normalize_date(value[name], unknown=False) if name == "created_at" else text(value[name], name)
            for name in (*required, "origin_ref", "created_at") if name in value}


def references(values, *, cited=False):
    """Distinct evidence references; ``cited`` ones are the 1 to 15 citations of an explanation."""
    ensure(isinstance(values, list), "References must be a list")
    for value in values:
        ensure(value == "self" or matches(FULL_HASH, value),
               "Evidence references must be full Git hashes or event-local self")
    result = list(dict.fromkeys(values))
    if cited:
        ensure(result, "An object change must cite supporting source events")
        ensure(len(result) <= 15, "An explanation may have at most 15 citations")
    return result


def change_details(explanation, citations, support_after, developments):
    ensure(len(text(explanation, "explanation").split()) <= 150, "An explanation may have at most 150 words")
    ensure(isinstance(developments, list), "developments must be a list")
    dated = []
    for item in developments:
        ensure(isinstance(item, dict) and set(item) == {"date", "description", "citations"},
               "A development requires date, description, and citations")
        dated.append({"date": normalize_date(item["date"]),
                      "description": text(item["description"], "development description"),
                      "citations": references(item["citations"], cited=True)})
    return {"explanation": explanation, "citations": references(citations, cited=True),
            "support_after": references(support_after), "developments": dated}
