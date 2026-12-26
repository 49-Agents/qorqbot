"""A relationship is an edge between two items, ``{type, id}``, from its source to its target. It belongs to one scope."""

from qorqut_operations.application.plans import rows
from qorqut_operations.contracts import new_id


def endpoints(edge):
    return tuple({"type": edge[f"{end}_type"], "id": edge[f"{end}_id"]} for end in ("from", "to"))


def edge_values(source, target, role, context=""):
    return {"from_type": source["type"], "from_id": source["id"], "to_type": target["type"], "to_id": target["id"],
            "role": role, "context": context}


def related_rows(uow, project_id, *, source=None, target=None, role=None):
    wanted = {} if role is None else {"role": role}
    for end, item in (("from", source), ("to", target)):
        if item:
            wanted |= {f"{end}_type": item["type"], f"{end}_id": item["id"]}
    return rows(uow, "relationships", project_id, where=" AND ".join(f"{name}=?" for name in wanted), parameters=[*wanted.values()])


def create_edge(builder, source, target, role, context="", *, identity=None, operation_name=None):
    """Plans a new relationship and returns its id."""
    identity = identity or new_id()
    builder.record("relationships", identity, None, {
        "id": identity, **edge_values(source, target, role, context), "created_at": builder.at, "updated_at": builder.at,
        "created_by": builder.ctx.principal_id}, operation_name=operation_name)
    return identity
