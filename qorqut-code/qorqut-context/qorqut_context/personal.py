from .controlled import GRAPH, stage
from .git_store import CONFIG_PATH, CURRENT_CONFIG
from .schema import ContextError, encode, ensure

_IRREMOVABLE = "The canonical personal context node cannot be removed"


def initialize(context):
    """Seeds a fresh store through an ordinary controlled edit, so that the blank person has source support."""
    snapshot = context.snapshot()
    ensure(snapshot.personal_context_node is None and not snapshot.nodes and not snapshot.events,
           "Personal context is seeded only during fresh initialization")
    node_id = context._allocate(snapshot.used_ids)
    event_id = context._allocate({*snapshot.used_ids, node_id})
    reason = "Provision the installation owner's blank canonical person node; no personal facts have been supplied."
    operation = {"op": "put_node", "explanation": reason, "citations": ["self"], "support_after": ["self"], "record": {
        "id": node_id, "summary": "Installation owner", "attributes": {"basic_entity_type": ["person"]}}}
    context.begin_edit({"format": GRAPH.FORMAT, "expected_revision": snapshot.revision, "rationale": reason,
                        "operations": [operation]},
                       submitted_by="system:personal-context-initialization", event_id=event_id,
                       record_context={"scope": {"kind": "global"},
                                       "provenance": {"operation": "personal_context_initialize"}})
    stage(context, event_id, operation)
    context.stage_handoff_note(event_id, "")
    base = context.publish(event_id)
    with context._lock():
        commit = context.git.commit({CONFIG_PATH: encode({**CURRENT_CONFIG, "personal_context_node": node_id})},
                                    context.runtime, base, "Identify the canonical personal context node")
        context.git.publish(commit, base)
        context.git.checkout(base, commit)
        context._ensure_index(context.snapshot())


def _ends(edge):
    return edge["from_id"], edge["to_id"]


def _is_person(node):
    return "person" in node["attributes"].get("basic_entity_type", [])


def touches(owner, kind, object_id, before, after):
    if kind == "node":
        return owner is not None and object_id == owner
    return kind == "edge" and owner is not None and any(edge and owner in _ends(edge) for edge in (before, after))


def edits_profile(snapshot, plan):
    affected = False
    for operation in plan["operations"]:
        verb, kind = operation["op"].split("_", 1)
        after = operation.get("record")
        object_id = operation["id"] if after is None else after["id"]
        if touches(snapshot.personal_context_node, kind, object_id, snapshot.records(kind).get(object_id), after):
            ensure((verb, kind) != ("remove", "node"), _IRREMOVABLE)
            affected = True
    return affected


def _with_a_person(owner, edge, nodes):
    """An end that is not in ``nodes`` yet is judged at publication."""
    if edge is None:
        return True
    others = [end for end in _ends(edge) if end != owner]
    return len(others) == 1 and (nodes.get(others[0]) is None or _is_person(nodes[others[0]]))


def validate_change(snapshot, kind, object_id, before, after, nodes, *, controlled_edit):
    """Ordinary filing changes only the owner's relationships with people; ``nodes`` are the nodes as they will be."""
    owner = snapshot.personal_context_node
    if not touches(owner, kind, object_id, before, after):
        if kind == "node" and not controlled_edit and before and after and _is_person(before) != _is_person(after):
            ensure(all({*_ends(edge)} != {owner, object_id} for edge in snapshot.edges.values()),
                   "The owner is connected to this record, so only Ordubashy changes whether it is a person: "
                   "keep that as it is and put the correction in the handoff note")
        return
    if kind == "node":
        ensure(after is not None, _IRREMOVABLE)
        ensure(_is_person(after), "The canonical personal context node must remain a person")
    if controlled_edit:
        return
    if kind == "node":
        raise ContextError("Only Ordubashy changes the owner's own record, through context_edit: put what the source "
                           "says about the owner in the handoff note")
    ensure(_with_a_person(owner, before, snapshot.nodes) and _with_a_person(owner, after, nodes),
           "Of the owner's relationships, filing changes only those with another person (a node whose "
           "basic_entity_type includes person), before and after the change: put any other one in the handoff note "
           "for Ordubashy")
