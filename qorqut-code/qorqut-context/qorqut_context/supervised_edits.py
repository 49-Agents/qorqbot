"""Supervised edits: one preserved supporting Markdown document plus explicit node/edge/note operations.

The batch is executed as a controlled GENERAL event with no model. The document is the add-only source
``foundation/supervised-edits/{event_id}.md``, kept byte for byte; the normalized plan and the document digest
are retained in the event's execution metadata so the intended edits can be verified independently of the prose.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import re

from . import input_modes as modes
from .graph_edits import (HANDOFF, check_changes, draft, is_controlled, kind, normalize_plan, object_id,  # noqa: F401
                          object_ids, stage)
from .schema import ContextError, digest, encode, identifier, note_record, object_record, record_path

FORMAT = "qorqut-supervised-edit-v1"
PREFIX = "foundation/supervised-edits/"
EXECUTION = "deterministic_supervised_edit"
NOUN = "supervised edit"
PUTS = {"put_node": "node", "put_edge": "edge", "put_note": "note"}
REMOVES = {"remove_node": "node", "remove_edge": "edge", "remove_note": "note"}
_MARKER = {"kind", "plan_digest", "document_digest", "plan"}


def source_path(event_id):
    return PREFIX + identifier(event_id) + ".md"


def metadata(event_id):
    return {"kind": "supervised_edit", "title": f"Supervised edit {identifier(event_id)}",
            "origin": "controlled_caller"}


def document(content, limit=modes.SOURCE_BYTES):
    """The supporting document bytes, validated as nonempty UTF-8 within the source ceiling."""
    if not isinstance(content, bytes):
        raise ContextError("The supervised supporting document must be bytes")
    if len(content) > limit:
        raise ContextError("The supervised supporting document exceeds the configured byte limit")
    try:
        body = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ContextError("The supervised supporting document must be UTF-8 text") from error
    if not body.strip():
        raise ContextError("The supervised supporting document must not be empty")
    return content


def document_digest(content):
    return hashlib.sha256(content).hexdigest()


def normalize(plan, limit=None):
    """The canonical plan, rejecting unknown fields, unsupported verbs and invalid records before any staging.

    ``limit`` is the byte ceiling a note's text must obey (``None`` when unknown).
    """
    return normalize_plan(plan, FORMAT, NOUN, PUTS, REMOVES, "put_/remove_ node, edge or note", "A record ID",
                          lambda kind, record: note_record(record, limit) if kind == "note" else object_record(kind, record))


def canonical(plan):
    try:
        return encode(plan)
    except UnicodeEncodeError as error:
        raise ContextError("A supervised edit must be valid UTF-8") from error


def marker(plan, content):
    """The execution metadata: the normalized plan and its digest, and the digest of the exact document bytes."""
    return {"kind": EXECUTION, "plan_digest": digest(plan), "document_digest": document_digest(content),
            "plan": deepcopy(plan)}


def expected_files(plan):
    """The exact bytes each operation leaves at its record path: the encoded normalized record, ``None`` for a removal."""
    return {record_path(kind(operation["op"]), object_id(operation)):
            encode(operation["record"]) if operation["op"] in PUTS else None
            for operation in plan["operations"]}


def check_commit(plan, read):
    """Verify, in the commit that introduced a supervised edit, every put's record and every removal's absence.

    ``read(paths)`` returns the bytes each path holds in that commit's tree (``None`` where absent). Only that
    commit is compared, so a later legitimate edit or removal of the same record never invalidates it.
    """
    expected = expected_files(plan)
    if read(sorted(expected)) != expected:
        raise ContextError("The supervised edit's records do not match its plan in the commit that published it")


def binding(record):
    """Shape check of a pending job or published event; ``True`` when it is a supervised edit.

    The reserved source prefix and the execution marker select this route only together, on an add-only
    GENERAL event with the fixed source metadata. Text, a filename or a claim of approval selects nothing.
    """
    source = record["source"]
    reserved = isinstance(source.get("path"), str) and source["path"].startswith(PREFIX)
    value = record.get("execution")
    mine = isinstance(value, dict) and value.get("kind") == EXECUTION
    if not reserved and not mine:
        return False
    if (not reserved or not mine or set(value) != _MARKER or not isinstance(value["plan"], dict) or
            not all(isinstance(value[key], str) and re.fullmatch(r"[0-9a-f]{64}", value[key])
                    for key in ("plan_digest", "document_digest"))):
        raise ContextError("The supervised-edit source prefix and execution marker must appear together and be valid")
    if not is_controlled(record, source_path, metadata):
        raise ContextError("The supervised execution marker is not bound to a supervised-edit source")
    return True


def bound_plan(record, content):
    """The plan of a supervised record after matching its marker to the exact document bytes and base; ``None`` if ordinary."""
    if not binding(record):
        return None
    if not isinstance(content, bytes):
        raise ContextError("The supervised supporting document bytes are missing")
    value = record["execution"]
    plan = normalize(value["plan"], record.get("source_bytes"))
    if (encode(plan) != encode(value["plan"]) or digest(plan) != value["plan_digest"] or
            document_digest(content) != value["document_digest"] or
            record.get("input_digest") != value["document_digest"]):
        raise ContextError("The execution marker does not match the normalized plan and document bytes")
    if plan["expected_revision"] != record["base_revision"]:
        raise ContextError("The supervised plan is not for this event's base")
    return plan


def check_event(event, files):
    """Validate a published supervised edit: marker, document bytes, base and exact recorded changes."""
    plan = bound_plan(event, files.get(event["source"]["path"]))
    if plan is not None:
        check_changes(event, plan, NOUN)
