from __future__ import annotations

import json

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import canonical_hash, plain

from ...graph_edits import FORMAT
from ...schema import pick, value_key
from ..queue.queue import require
from ..reading.schemas import PERSONAL_HIDDEN
from .graph_edit import PERSONAL_OPERATION as NAME

EXPLANATION_WORDS = 150


def _text(limit, **more):
    return {"type": "string", "minLength": 1, "maxLength": limit, **more}


_MODES = ["add", "replace", "remove"]
_FACT = schema({
    "field": _text(200, description=instruction_text("personal-edit-the-field-s-name-an-existing-field-is")),
    "values": {"type": "array", "items": {"type": ["string", "number", "boolean"]}, "maxItems": 100},
    "mode": {"enum": _MODES, "default": "add",
             "description": instruction_text("personal-edit-add-keeps-what-the-field-holds-and-adds")}}, ("field",))
INPUT = schema({
    "facts": {"type": "array", "items": _FACT, "minItems": 1, "maxItems": 40},
    "summary": _text(1000, description=instruction_text("personal-edit-a-new-one-line-summary-of-the-owner")),
    "statement": _text(8000, description=instruction_text("personal-edit-the-owner-s-own-words-or-the-source")),
    "source": _text(500, description=instruction_text("personal-edit-where-it-was-said-a-thread-form-message")),
    "date": {"type": "string", "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
             "description": instruction_text("personal-edit-the-day-it-was-said-yyyy-mm-dd")}}, ("statement",))
_OUTPUT = {"status": {"const": "queued"}, "fields": {"type": "array", "items": {"type": "string"}},
           "note": {"type": "string"}, "input": {"type": "object"}, "execution": {"type": "object"}}
OUTPUT = schema(_OUTPUT, tuple(_OUTPUT))


def _need(condition, field, message):
    require(condition, message, field_errors={field: message})


def _name(field):
    return " ".join(field.split())


def _keyed(values):
    return {value_key(value): value for value in values}


def merged(record: dict, arguments: dict) -> tuple[dict, list[str]]:
    """The record after ``arguments`` and the names of the fields that changed, ``summary`` among them."""
    attributes, changed, named = {name: list(values) for name, values in record["attributes"].items()}, [], set()
    spelled = {name.casefold(): name for name in attributes}  # A field keeps the case the record holds it in.
    for index, fact in enumerate(arguments.get("facts") or ()):
        field, values_field, name = f"facts[{index}].field", f"facts[{index}].values", _name(fact["field"])
        key, mode, values = name.casefold(), fact.get("mode", "add"), fact.get("values") or ()
        _need(name, field, "A fact names its field")
        _need(key not in map(str.casefold, PERSONAL_HIDDEN), field,
              f"{name} is the record's own type marker, not a fact about the owner")
        _need(key not in named, field, f"{name} is named twice; give each field once")
        _need(all(not isinstance(value, str) or value.strip() for value in values), values_field, "A value is not empty text")
        _need(values or mode == "remove", values_field,
              f"{mode} needs at least one value; use mode remove to take a field out")
        named.add(key)
        name = spelled.setdefault(key, name)
        given, before = _keyed(values), _keyed(attributes.get(name, ()))
        if mode == "remove":
            after = {kept: value for kept, value in before.items() if given and kept not in given}
        else:
            after = given if mode == "replace" else {**before, **given}
        if list(after) == list(map(value_key, attributes.get(name, ()))):
            continue
        changed.append(name)
        if after:
            attributes[name] = list(after.values())
        else:
            del attributes[name]
    summary = arguments.get("summary", record["summary"])
    return ({"id": record["id"], "summary": summary, "attributes": attributes},
            changed + (["summary"] if summary != record["summary"] else []))


def pending_removals(snapshot, arguments, uow) -> dict:
    """By folded field name, the queued personal edits that go first and the hashes of the values to remove (none: all).

    The new edit is planned on the published record, so ``plan_on`` repeats these removals on what those edits publish."""
    owner = snapshot.personal_context_node
    wanted = {_name(fact["field"]).casefold(): [canonical_hash(value_key(value)) for value in fact.get("values", ())]
              for fact in arguments.get("facts", ()) if fact.get("mode") == "remove"}
    queued = uow.connection.execute(
        "SELECT edit.reserved_event_id, json_extract(edit.plan_json, '$.operations[0].record.attributes') "
        "FROM context_graph_edits edit JOIN context_inputs i ON i.id = edit.input_id "
        "WHERE i.state NOT IN ('published','discarded') AND json_extract(edit.attribution_json, '$.operation') = ? "
        "AND json_extract(edit.plan_json, '$.operations[0].record.id') = ? ORDER BY i.sequence",
        (NAME, owner)).fetchall() if wanted and owner else ()
    if not queued:
        return {}
    held = set()
    for attributes in (snapshot.nodes[owner]["attributes"], *(json.loads(row[1]) for row in queued)):
        for name, values in attributes.items():
            chosen = wanted.get(key := _name(name).casefold())
            if chosen == [] or chosen and any(canonical_hash(value_key(value)) in chosen for value in values):
                held.add(key)
    events = [row[0] for row in queued]
    return {key: {"events": events, "values": wanted[key]} for key in sorted(held)}


def plan_for(snapshot, arguments: dict, *, removals=None) -> tuple[dict, list[str]]:
    """The graph-edit plan that makes ``arguments`` true of the published record, and the names of the changed fields."""
    owner = snapshot.personal_context_node
    stored = owner and snapshot.nodes.get(owner)
    require(stored, "This installation has no personal record to update", "operation_unavailable")
    record, changed = merged({"id": owner, **pick(stored, "summary", "attributes")}, arguments)
    folded = set(map(str.casefold, changed))
    changed += [key for key in removals or () if key not in folded]
    require(changed, "The record already holds exactly this, so nothing was saved. Read personal_get to see it.", "no_change")
    origin = "".join(f" {label} {arguments[name]}." for label, name in (("Stated", "date"), ("Source:", "source"))
                     if arguments.get(name))
    explanation = f"Owner's record updated ({', '.join(changed)}).{origin}"
    words = explanation.split()
    if len(words) > EXPLANATION_WORDS:
        explanation = " ".join(words[:EXPLANATION_WORDS - 1]) + " …"
    return {"format": FORMAT, "expected_revision": snapshot.revision, "rationale": arguments["statement"] + origin,
            "operations": [{"op": "put_node", "record": record, "explanation": explanation, "citations": ["self"],
                            "support_after": [*snapshot.support.get(("node", owner), ()), "self"]}]}, changed


class PersonalEdits:
    """``personal_set``: a queued graph edit of the owner's record, built from the facts that change."""

    def __init__(self, graph_edits):
        self.edits = graph_edits

    def prepare(self, ctx, arguments, options, uow, clock):
        arguments = plain(arguments)
        _need(arguments.get("facts") or "summary" in arguments, "facts", "Give at least one fact, or a new summary")
        snapshot = self.edits._head()
        removals = pending_removals(snapshot, arguments, uow)
        return self.edits.prepare(ctx, arguments, options, uow, clock, operation=NAME, title="Personal Record Update",
                                  edit=plan_for(snapshot, arguments, removals=removals)[0], pending_removals=removals)

    def apply(self, ctx, plan, uow) -> dict:
        result, arguments = self.edits.apply(ctx, plan, uow), plain(plan.arguments)
        return {"status": "queued", "fields": [*(_name(fact["field"]) for fact in arguments.get("facts") or ()),
                                               *(name for name in ("summary",) if name in arguments)],
                "note": instruction_text("personal-edit-queued-with-nothing-ahead-it-publishes-within"), **result}
