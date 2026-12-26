"""Explicit graph-edit plans: fixed typed operations executed as a controlled GENERAL event, with no model."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re

from . import input_modes as modes
from .schema import ContextError, change_details, digest, encode, identifier, object_record, text

FORMAT = "qorqut-graph-edit-v1"
PREFIX = "foundation/edits/"
EXECUTION = "deterministic_graph_edit"
NOUN = "graph edit"
METADATA = {"kind": "graph_edit", "title": "Explicit graph edit", "origin": "controlled_caller"}
HANDOFF = {"disposition": "empty", "text": ""}
PUTS = {"put_node": "node", "put_edge": "edge"}
REMOVES = {"remove_node": "node", "remove_edge": "edge"}
_PLAN = {"format", "expected_revision", "rationale", "operations"}
_PUT = {"op", "record", "explanation", "citations", "support_after"}
_REMOVE = {"op", "id", "explanation", "citations"}


def source_path(event_id):
    return PREFIX + identifier(event_id) + ".txt"


def kind(verb):
    return verb.split("_", 1)[1]


def object_id(operation):
    return operation["record"]["id"] if "record" in operation else operation["id"]


def object_ids(plan):
    return {object_id(operation) for operation in plan["operations"]}


def normalize(plan):
    """The canonical plan, rejecting unknown fields, unsupported verbs and invalid records before any staging."""
    return normalize_plan(plan, FORMAT, NOUN, PUTS, REMOVES, "put_node, put_edge, remove_node or remove_edge", "An object ID",
                          object_record)


def normalize_plan(plan, form, noun, puts, removes, verbs, subject, record_of):
    """The canonical plan of either controlled format; ``record_of(kind, record)`` validates one put's record.

    Existing record, explanation, citation and support validators are reused; nothing is allocated, inferred or merged.
    ``verbs`` and ``subject`` are the wording of the refusals of an unsupported verb and of a repeated ID.
    """
    if not isinstance(plan, dict) or set(plan) != _PLAN:
        raise ContextError(f"A {noun} requires exactly {sorted(_PLAN)}")
    if plan["format"] != form:
        raise ContextError(f"Unsupported {noun} format; expected {form}")
    expected_revision = modes.full_commit(plan["expected_revision"], "expected_revision")
    rationale = text(plan["rationale"], "rationale")
    if not isinstance(plan["operations"], list) or not plan["operations"]:
        raise ContextError(f"A {noun} requires a nonempty operations list")
    seen, result = set(), []
    for item in plan["operations"]:
        if not isinstance(item, dict):
            raise ContextError(f"Every {noun} operation must be an object")
        verb = item.get("op")
        if not isinstance(verb, str) or verb not in puts and verb not in removes:
            raise ContextError(f"Unsupported {noun} verb; use {verbs}")
        fields = _PUT if verb in puts else _REMOVE
        if set(item) != fields:
            raise ContextError(f"{verb} requires exactly {sorted(fields)}")
        if verb in puts:
            entry = {"op": verb, "record": record_of(kind(verb), item["record"])}
        else:
            entry = {"op": verb, "id": identifier(item["id"])}
        details = change_details(item["explanation"], item["citations"], item.get("support_after", []), [])
        entry.update({name: details[name] for name in ("explanation", "citations", "support_after") if name in fields})
        if object_id(entry) in seen:
            raise ContextError(f"{subject} may appear once in a {noun}")
        seen.add(object_id(entry))
        result.append(entry)
    return {"format": form, "expected_revision": expected_revision, "rationale": rationale, "operations": result}


def canonical(plan):
    try:
        return encode(plan)
    except UnicodeEncodeError as error:
        raise ContextError("A graph edit must be valid UTF-8") from error


def load(content):
    """The plan whose canonical encoding is exactly ``content``."""
    try:
        value = json.loads(content)
    except (UnicodeDecodeError, ValueError) as error:
        raise ContextError("The graph-edit source is not a valid plan") from error
    plan = normalize(value)
    if canonical(plan) != content:
        raise ContextError("The graph-edit source is not the canonical plan encoding")
    return plan


def marker(plan):
    return {"kind": EXECUTION, "plan_digest": digest(plan)}


def draft(plan):
    """The exact draft a plan stages: each operation's record or removal with its attribution and no developments."""
    return {f"{kind(operation['op'])}:{object_id(operation)}": {
        "kind": kind(operation["op"]), "id": object_id(operation), "record": deepcopy(operation.get("record")),
        "explanation": operation["explanation"], "citations": list(operation["citations"]),
        "support_after": list(operation.get("support_after", ())), "developments": []}
        for operation in plan["operations"]}


def stage(context, event_id, operation):
    """Stage one operation through the ordinary draft primitives."""
    details = {"explanation": operation["explanation"], "citations": list(operation["citations"])}
    if "record" in operation:
        getattr(context, operation["op"])(event_id, deepcopy(operation["record"]),
                                          support_after=list(operation["support_after"]), **details)
    else:
        getattr(context, operation["op"])(event_id, operation["id"], **details)


def is_controlled(record, path_of, metadata_of):
    """Whether a record is an add-only GENERAL event whose source has the path and metadata of its own event ID."""
    source = record["source"]
    return (record.get("input_mode") == modes.GENERAL and record.get("operation") == "add" and
            "action" not in record and "action_associations" not in record and
            source.get("path") == path_of(record["id"]) and
            {key: member for key, member in source.items() if key not in ("id", "path")} == metadata_of(record["id"]))


def binding(record):
    """Shape check of a pending job or published event; ``True`` when it is a controlled graph edit.

    The reserved source prefix and the execution marker must appear together, only on an add-only
    GENERAL event with the fixed source metadata.
    """
    source = record["source"]
    reserved = isinstance(source.get("path"), str) and source["path"].startswith(PREFIX)
    if "execution" not in record:
        if reserved:
            raise ContextError("The reserved graph-edit source prefix requires a deterministic execution marker")
        return False
    value = record["execution"]
    if (not isinstance(value, dict) or set(value) != {"kind", "plan_digest"} or value["kind"] != EXECUTION or
            not isinstance(value["plan_digest"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["plan_digest"])):
        raise ContextError("Invalid deterministic execution marker")
    if not reserved or not is_controlled(record, source_path, lambda _: METADATA):
        raise ContextError("The deterministic execution marker is not bound to a controlled graph-edit source")
    return True


def bound_plan(record, content):
    """The plan of a controlled record after matching its marker to the canonical bytes and base; ``None`` if ordinary."""
    if not binding(record):
        return None
    if not isinstance(content, bytes):
        raise ContextError("The graph-edit source bytes are missing")
    plan = load(content)
    if (digest(plan) != record["execution"]["plan_digest"] or
            record.get("input_digest") != hashlib.sha256(content).hexdigest()):
        raise ContextError("The execution marker does not match the canonical plan bytes")
    if plan["expected_revision"] != record["base_revision"]:
        raise ContextError("The graph-edit plan is not for this event's base")
    return plan


def check_event(event, files):
    """Validate a published controlled edit: marker, canonical bytes, base and exact recorded changes."""
    plan = bound_plan(event, files.get(event["source"]["path"]))
    if plan is not None:
        check_changes(event, plan, NOUN)


def check_changes(event, plan, noun):
    """Require a published event to record exactly the changes its plan stages, and no handoff note."""
    expected = draft(plan)
    changes = event["changes"]
    if (encode(event.get("handoff_note")) != encode(HANDOFF) or len(changes) != len(expected) or
            len({(change["kind"], change["id"]) for change in changes}) != len(changes)):
        raise ContextError(f"The published {noun} does not match its plan")
    for change in changes:
        wanted = expected.get(f"{change['kind']}:{change['id']}")
        removed = wanted is not None and wanted["record"] is None
        if (wanted is None or (change["operation"] == "remove") != removed or
                encode({key: member for key, member in change.items() if key != "operation"}) !=
                encode({key: member for key, member in wanted.items() if key != "record"})):
            raise ContextError(f"The published {noun} does not match its plan")
