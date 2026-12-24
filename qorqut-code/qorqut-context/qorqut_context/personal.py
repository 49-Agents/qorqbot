"""The installation owner's canonical person node; attributes remain ordinary Context data."""
from __future__ import annotations

from .schema import ContextError


def initialize(context):
    """Called only by fresh initialization, before the installation serves readers.

    Seed through the ordinary event machinery so even the blank person has valid
    source support and a Global creation scope. No historical profile is inferred.
    """
    from . import graph_edits
    from .git_store import CONFIG_PATH, CURRENT_CONFIG
    from .schema import encode

    snapshot = context.snapshot()
    if snapshot.personal_context_node is not None or snapshot.nodes or snapshot.events:
        raise ContextError("Personal context is seeded only during fresh initialization")
    node_id = context._allocate(snapshot.used_ids)
    event_id = context._allocate(snapshot.used_ids | {node_id})
    explanation = "Provision the installation owner's blank canonical person node; no personal facts have been supplied."
    operation = {"op": "put_node", "record": {
        "id": node_id, "summary": "Installation owner", "attributes": {"basic_entity_type": ["person"]}},
        "explanation": explanation, "citations": ["self"], "support_after": ["self"]}
    plan = {"format": graph_edits.FORMAT, "expected_revision": snapshot.revision,
            "rationale": explanation, "operations": [operation]}
    context.begin_edit(plan, submitted_by="system:personal-context-initialization", event_id=event_id,
                       record_context={"scope": {"kind": "global"},
                                       "provenance": {"operation": "personal_context_initialize"}})
    graph_edits.stage(context, event_id, operation)
    context.stage_handoff_note(event_id, "")
    context.publish(event_id)
    with context._lock():
        before = context.snapshot().revision
        commit = context.git.commit({CONFIG_PATH: encode({**CURRENT_CONFIG, "personal_context_node": node_id})},
                                    context.runtime, before, "Identify the canonical personal context node")
        context.git.publish(commit, before)
        context.git.checkout(before, commit)
        context._ensure_index(context.snapshot())


def touches(node_id, kind, object_id, before, after):
    """A profile edit includes changes to either end of its relationships."""
    if node_id is None:
        return False
    if kind == "node":
        return object_id == node_id
    return kind == "edge" and any(
        record and node_id in (record["from_id"], record["to_id"])
        for record in (before, after))


def edits_profile(snapshot, plan):
    affected = False
    for operation in plan["operations"]:
        verb, kind = operation["op"].split("_", 1)
        after = operation.get("record")
        object_id = after["id"] if after is not None else operation["id"]
        before = snapshot.records(kind).get(object_id)
        if touches(snapshot.personal_context_node, kind, object_id, before, after):
            if kind == "node" and verb == "remove":
                raise ContextError("The canonical personal context node cannot be removed")
            affected = True
    return affected


def _is_person(node):
    return "person" in node["attributes"].get("basic_entity_type", [])


def _with_a_person(owner, edge, nodes):
    """Whether ``edge`` joins the owner and another person, in either direction. No edge is no objection, and an end
    that is neither published nor staged yet is judged at publication."""
    if edge is None:
        return True
    ends = [edge["from_id"], edge["to_id"]]
    if owner not in ends:
        return False
    ends.remove(owner)
    other = nodes.get(ends[0])
    return ends[0] != owner and (other is None or _is_person(other))


def validate_change(snapshot, kind, object_id, before, after, nodes, *, controlled_edit):
    """Ordinary filing maintains the owner's relationships with people; the rest of their profile is Ordubashy's.

    ``before`` is the published record, ``after`` the changed one, and ``nodes`` holds the nodes as they will be:
    the staged ones over the published ones at draft time, the final draft at publication.
    """
    owner = snapshot.personal_context_node
    if not touches(owner, kind, object_id, before, after):
        # Changing what the other end is would move the relationship across the line without touching it.
        if (not controlled_edit and kind == "node" and before and after and _is_person(before) != _is_person(after)
                and any({edge["from_id"], edge["to_id"]} == {owner, object_id} for edge in snapshot.edges.values())):
            raise ContextError("The owner is connected to this record, so only Ordubashy changes whether it is a "
                               "person: keep that as it is and put the correction in the handoff note")
        return
    if kind == "node":
        if after is None:
            raise ContextError("The canonical personal context node cannot be removed")
        if not _is_person(after):
            raise ContextError("The canonical personal context node must remain a person")
    if controlled_edit:
        return
    if kind == "node":
        raise ContextError("Only Ordubashy changes the owner's own record, through context_edit: put what the source "
                           "says about the owner in the handoff note")
    if not (_with_a_person(owner, before, snapshot.nodes) and _with_a_person(owner, after, nodes)):
        raise ContextError("Of the owner's relationships, filing changes only those with another person (a node whose "
                           "basic_entity_type includes person), before and after the change: put any other one in the "
                           "handoff note for Ordubashy")
