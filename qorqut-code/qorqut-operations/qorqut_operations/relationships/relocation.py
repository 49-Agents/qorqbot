"""Relationships of Tables and project documents that move to another project, and of records that have moved.

An edge moves along when each other end moves too, is an agent, or is already in the destination. Any other stays in the scope where
it was written, as history that both ends still show. So does one with review decisions, which cannot be rewritten; for a workflow
role that would split live work, so it stops the move."""

from __future__ import annotations

from qorqut_operations.storage.record_moves import moved_location as moved_record
from qorqut_operations.tasks.relocation import WORKFLOW_ROLES, TaskRelocation, _by_ids, blocker, existing_tables
from qorqut_operations.tasks.relocation import moved_location as moved_task

DOCUMENT_ENDS = frozenset({"material", "person", "topic", "document"})  # item types whose records are documents


def current_place(uow, kind, scope, identity):
    """The scope that now has the record which an edge written in ``scope`` names; ``scope`` itself in any doubt."""
    if kind == "task":
        return moved_task(uow, scope, identity) or scope
    if kind == "table" or kind in DOCUMENT_ENDS:
        return moved_record(uow, "table" if kind == "table" else "document", scope, identity) or scope
    return scope


def classify(uow, source, destination, moving):
    """For the edges of ``moving``, a set of ``(type, id)``: those that move, how many stay, the blockers, and what the fingerprint of
    the move covers."""
    connection, found = uow.connection, {}
    for item in moving:
        for end in ("from", "to"):
            found |= {edge["id"]: edge for edge in connection.execute(
                f"SELECT * FROM relationships WHERE project_id=? AND {end}_type=? AND {end}_id=?", (source, *item))}
    edges = [found[identity] for identity in sorted(found)]
    reviewed = TaskRelocation.reviewed(connection, source, edges) if edges and "context_reviews" in existing_tables(uow) else ()
    carried, historical, blockers = [], 0, []
    for edge in edges:
        ends = {(edge["from_type"], edge["from_id"]), (edge["to_type"], edge["to_id"])}
        travels = all(kind == "agent" or current_place(uow, kind, source, identity) == destination for kind, identity in ends - {*moving})
        if travels and edge["id"] not in reviewed:
            carried.append(edge)
        elif travels and edge["role"] in WORKFLOW_ROLES:
            blockers.append(blocker("reviewed_relationship", "A moved relationship has Context review decisions that cannot be rewritten"))
        else:
            historical += 1
    if next(_by_ids(connection, "SELECT 1 FROM relationships WHERE project_id=? AND id IN ", destination,
                    [edge["id"] for edge in carried]), None):
        blockers.append(blocker("relationship_id_exists", "The destination project already has a relationship with the same id"))
    return carried, historical, blockers, [[edge["id"], edge["revision"], edge["role"]] for edge in edges]


def carry(uow, source, destination, edges):
    uow.connection.executemany("UPDATE relationships SET project_id=? WHERE project_id=? AND id=?",
                               [(destination, source, edge["id"]) for edge in edges])
