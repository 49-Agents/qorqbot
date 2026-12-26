from __future__ import annotations

import json

from qorqut_operations.contracts import utc_now

from ..queue.queue import insert, require, require_system, source_path, stored_input
from .schema import SOURCE_KINDS

SCOPE_CONFLICT = "source_scope_conflict"
UNBOUND = "source_unbound"


def require_driver(uow, driver_id) -> None:
    require_system(uow, driver_id, "bind or check Context sources")


def identity(uow, row) -> dict:
    if row["input_kind"] == "general":
        key = source_path(json.loads(row["payload_json"])["path"], controlled=True)
    else:
        key = row["item_id"]
        require(uow.connection.execute(
            "SELECT 1 FROM action_revisions WHERE action_id=? AND revision=? AND project_id IS ? AND operation=?",
            (key, row["revision"], row["project_id"], row["operation"])).fetchone(),
            "The Action input does not match its stored revision")
    return {"kind": row["input_kind"], "key": key, "project_id": row["project_id"], "operation": row["operation"]}


def binding(uow, kind: str, key: str):
    require(kind in SOURCE_KINDS, "Unknown Context source kind")
    row = uow.connection.execute("SELECT * FROM context_source_bindings WHERE source_kind=? AND source_key=?",
                                 (kind, key)).fetchone()
    return row and dict(row)


def reserve_source(uow, *, driver_id: str, input_id: str, exists: bool) -> dict:
    """Verify that the input's scope owns its source, or bind the source to it on the first ``add``.

    ``exists`` is whether the published Context holds the source now. An unowned source that exists is never adopted.
    """
    require_driver(uow, driver_id)
    source = identity(uow, stored_input(uow, input_id))
    operation, bound = source.pop("operation"), binding(uow, source["kind"], source["key"])
    if bound:
        require(bound["project_id"] == source["project_id"],
                "This Context source belongs to another scope and cannot be changed from this one", SCOPE_CONFLICT)
        return {**source, "binding": "verified"}
    require(operation == "add", f"This Context source has no recorded owner, so it cannot be {operation}ed", UNBOUND)
    require(not exists, "A Context source already exists here with no recorded owner, so it cannot be added over", UNBOUND)
    insert(uow, "context_source_bindings", source_kind=source["kind"], source_key=source["key"],
           project_id=source["project_id"], bound_by_input=input_id, bound_at=utc_now())
    return {**source, "binding": "reserved"}
