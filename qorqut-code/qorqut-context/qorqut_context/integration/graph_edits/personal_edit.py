"""``personal_set``: the owner's record changed by naming the facts that change, not by rewriting the record.

The owner's record is one person node whose attributes are its facts. ``context_edit`` changes it only with a plan that
carries the whole record, so a one-line fact meant reading the record, copying every unrelated attribute into a
``put_node`` and adding support and citations by hand. ``personal_set`` takes the facts (a field, its values and whether
they are added, replace what is there or are removed), the statement they come from, its source and its date, and builds
that plan itself from the published record: same node, same summary unless one is given, every other attribute kept,
the present support kept and this edit cited as ``self``.

Nothing else is new. The plan is admitted by ``GraphEdits.prepare`` exactly as a ``context_edit`` plan is: the same
personal-record authority (the configured Ordubashy only), the same binding and queue input, the same driver and the same
published event. The record's relationships to other nodes stay with ``context_edit``.

The edit waits its turn in the shared queue like any other input. When its turn comes it is published on the head. If
something ahead of it changed the owner's record, its change is merged onto the current record field by field
(``graph_edit.merged_put``); only a change to a field (or support entry) it also changes refuses it as ``stale_base``, and the
driver then discards it with a notice, nothing saved, so the caller reads the record again and sends the facts again.
"""

from __future__ import annotations

import json

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_context.integration.reading.schemas import PERSONAL_HIDDEN
from qorqut_context import graph_edits as library
from qorqut_context.schema import value_key
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, canonical_hash, plain

NAME = "personal_set"
MODES = ("add", "replace", "remove")
EXPLANATION_WORDS = 150

_VALUE = {"type": ["string", "number", "boolean"]}
FACT = schema({
    "field": {"type": "string", "minLength": 1, "maxLength": 200,
              "description": instruction_text('personal-edit-the-field-s-name-an-existing-field-is')},
    "values": {"type": "array", "items": _VALUE, "maxItems": 100},
    "mode": {"enum": list(MODES), "default": "add",
             "description": instruction_text('personal-edit-add-keeps-what-the-field-holds-and-adds')}}, ("field",))
INPUT = schema({
    "facts": {"type": "array", "items": FACT, "minItems": 1, "maxItems": 40},
    "summary": {"type": "string", "minLength": 1, "maxLength": 1000,
                "description": instruction_text('personal-edit-a-new-one-line-summary-of-the-owner')},
    "statement": {"type": "string", "minLength": 1, "maxLength": 8000,
                  "description": instruction_text('personal-edit-the-owner-s-own-words-or-the-source')},
    "source": {"type": "string", "minLength": 1, "maxLength": 500,
               "description": instruction_text('personal-edit-where-it-was-said-a-thread-form-message')},
    "date": {"type": "string", "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
             "description": instruction_text('personal-edit-the-day-it-was-said-yyyy-mm-dd')}}, ("statement",))


def _invalid(field: str, message: str) -> DomainError:
    return DomainError("validation_error", message, field_errors={field: message})


def merged(record: dict, arguments: dict) -> tuple[dict, list[str]]:
    """The record after ``arguments`` and the names of the fields that changed (``summary`` among them when it did).

    A field named in a different case than the record holds it is that same field. ``add`` keeps what is there, ``replace``
    makes the field exactly the given values and ``remove`` takes the given values out, or the whole field when none are
    given. A fact the record already holds, or a removal of what it does not hold, changes nothing."""
    attributes = {name: list(members) for name, members in record["attributes"].items()}
    held = {name.casefold(): name for name in attributes}
    changed, seen = [], set()
    for index, fact in enumerate(arguments.get("facts") or ()):
        where = f"facts[{index}]"
        name = " ".join(fact["field"].split())
        if not name:
            raise _invalid(f"{where}.field", "A fact names its field")
        if name.casefold() in {hidden.casefold() for hidden in PERSONAL_HIDDEN}:
            raise _invalid(f"{where}.field", f"{name} is the record's own type marker, not a fact about the owner")
        if name.casefold() in seen:
            raise _invalid(f"{where}.field", f"{name} is named twice; give each field once")
        seen.add(name.casefold())
        name = held.setdefault(name.casefold(), name)
        mode, values = fact.get("mode", "add"), list(fact.get("values") or ())
        if any(isinstance(value, str) and not value.strip() for value in values):
            raise _invalid(f"{where}.values", "A value is not empty text")
        if mode != "remove" and not values:
            raise _invalid(f"{where}.values", f"{mode} needs at least one value; use mode remove to take a field out")
        before = attributes.get(name, [])
        keys = {value_key(value) for value in values}
        if mode == "replace":
            after = values
        elif mode == "add":
            present = {value_key(value) for value in before}
            after = before + [value for value in values if value_key(value) not in present]
        else:
            after = [value for value in before if value_key(value) not in keys] if values else []
        # The library keeps the first of equal values, so compare what it would store.
        after = list({value_key(value): value for value in after}.values())
        if [value_key(value) for value in after] == [value_key(value) for value in before]:
            continue
        if after:
            attributes[name] = after
        else:
            attributes.pop(name, None)
        changed.append(name)
    summary = arguments.get("summary", record["summary"])
    if summary != record["summary"]:
        changed.append("summary")
    return {"id": record["id"], "summary": summary, "attributes": attributes}, changed


def _words(text: str, limit: int) -> str:
    words = text.split()
    return text if len(words) <= limit else " ".join(words[:limit - 1]) + " …"


def pending_removals(snapshot, arguments, uow):
    """Bind removals to already queued personal writes, never unrelated future edits.

    Store only event IDs, normalized field keys and hashes of selected values. The graph edit
    still carries a single complete put of the published record. Its attribution allows recovery
    to reconstruct the withdrawal when a known predecessor publishes first.
    """
    wanted = {" ".join(f["field"].split()).casefold(): [canonical_hash(value_key(v)) for v in f.get("values", ())]
              for f in arguments.get("facts", ()) if f.get("mode") == "remove"}
    if not wanted or not snapshot.personal_context_node:
        return {}
    # A preceding removal can have an empty put at its base and still change this field
    # when rebased. Bind every earlier personal edit for this node, including those
    # predecessors, but only create an intent for values actually requested.
    pending = []
    relevant = set()
    rows = uow.connection.execute("""
        SELECT g.reserved_event_id, json_extract(g.plan_json, '$.operations[0].record.attributes') AS attrs
          FROM context_graph_edits g JOIN context_inputs i ON i.id=g.input_id
         WHERE i.state NOT IN ('published','discarded')
           AND json_extract(g.attribution_json,'$.operation')='personal_set'
           AND json_extract(g.plan_json, '$.operations[0].record.id')=?
         ORDER BY i.sequence""", (snapshot.personal_context_node,))

    def consider(attrs):
        for name, values in attrs.items():
            key = " ".join(name.split()).casefold()
            if key in wanted and (not wanted[key] or any(canonical_hash(value_key(v)) in wanted[key] for v in values)):
                relevant.add(key)

    for row in rows:
        pending.append(row["reserved_event_id"])
        consider(json.loads(row["attrs"]))
    if not pending:
        return {}
    consider(snapshot.nodes[snapshot.personal_context_node]["attributes"])
    return {key: {"events": pending, "values": wanted[key]} for key in sorted(relevant)}


def plan_for(snapshot, arguments: dict, *, removals=None) -> tuple[dict, list[str]]:
    """The ``qorqut-graph-edit-v1`` plan that makes ``arguments`` true of the published record, and the changed fields."""
    node_id = snapshot.personal_context_node
    stored = snapshot.nodes.get(node_id) if node_id else None
    if stored is None:
        raise DomainError("operation_unavailable", "This installation has no personal record to update")
    record, changed = merged({"id": node_id, "summary": stored["summary"], "attributes": stored["attributes"]}, arguments)
    for key in removals or {}:
        if key not in {field.casefold() for field in changed}:
            changed.append(key)
    if not changed:
        raise DomainError("no_change", "The record already holds exactly this, so nothing was saved. Read personal_get to see it.")
    origin = "".join((f" Stated {arguments['date']}." if arguments.get("date") else "",
                      f" Source: {arguments['source']}." if arguments.get("source") else ""))
    explanation = _words(f"Owner's record updated ({', '.join(changed)}).{origin}", EXPLANATION_WORDS)
    operation = {"op": "put_node", "record": record, "explanation": explanation, "citations": ["self"],
                 "support_after": [*snapshot.support.get(("node", node_id), ()), "self"]}
    return {"format": library.FORMAT, "expected_revision": snapshot.revision,
            "rationale": f"{arguments['statement']}{origin}", "operations": [operation]}, changed


OUTPUT = schema({"status": {"const": "queued"}, "fields": {"type": "array", "items": {"type": "string"}},
                 "note": {"type": "string"}, "input": {"type": "object"}, "execution": {"type": "object"}},
                ("status", "fields", "note", "input", "execution"))


class PersonalEdits:
    """Prepare and apply ``personal_set`` over the composed ``GraphEdits``."""

    def __init__(self, graph_edits):
        self.edits = graph_edits

    def prepare(self, ctx, arguments, options, uow, clock):
        arguments = plain(arguments)
        if not arguments.get("facts") and "summary" not in arguments:
            raise _invalid("facts", "Give at least one fact, or a new summary")
        snapshot = self.edits._head()
        removals = pending_removals(snapshot, arguments, uow)
        plan, _ = plan_for(snapshot, arguments, removals=removals)
        return self.edits.prepare(ctx, arguments, options, uow, clock, operation=NAME, edit=plan,
                                  title="Personal Record Update", pending_removals=removals)

    def apply(self, ctx, plan, uow) -> dict:
        result = self.edits.apply(ctx, plan, uow)
        arguments = plain(plan.arguments)
        fields = [" ".join(fact["field"].split()) for fact in arguments.get("facts") or ()]
        return {"status": "queued", "fields": fields + (["summary"] if "summary" in arguments else []),
                "note": instruction_text('personal-edit-queued-with-nothing-ahead-it-publishes-within'), **result}
