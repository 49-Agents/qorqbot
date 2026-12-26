from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.plans import IDENTITY, ref
from qorqut_operations.contracts import DomainError
from qorqut_operations.relationships import create_edge, endpoints, related_rows
from .vocabulary import RESOURCE_TYPES, document_type

TASK_IDS = {"type": "array", "maxItems": 200, "items": IDENTITY, "uniqueItems": True,
            "description": instruction_text('associations-existing-tasks-in-this-project-to-relate-the')}


def source_item(ctx, uow, kind, identity, builder=None):
    """The item that a resource of the table ``kind`` is known as; a document may still be an insert of the plan being built."""
    if kind != "documents":
        return {"type": RESOURCE_TYPES[kind], "id": identity}
    document = uow.repository("documents", project_id=ctx.project_id).get(identity)
    if document is None and builder:
        inserted = {change.resource.resource_id: change.values for change in builder.changes
                    if (change.resource.resource_type, change.action) == ("documents", "insert")}
        document = inserted.get(identity)
    if document is None:
        raise DomainError("not_found", "Document not found")
    return {"type": document_type(document), "id": identity}


def link_new_resource(builder, uow, kind, identity, task_ids=(), *, inherit_from=None, item_resolver=None):
    """Plans that the new resource concerns the Tasks, and also those that the document ``inherit_from`` concerns."""
    ctx, wanted, item_resolver = builder.ctx, set(task_ids), item_resolver or source_item
    if not wanted and not inherit_from:
        return
    item = item_resolver(ctx, uow, kind, identity, builder)
    if inherit_from:
        origin = item_resolver(ctx, uow, "documents", inherit_from)
        for edge in (*related_rows(uow, ctx.project_id, source=origin), *related_rows(uow, ctx.project_id, target=origin)):
            if edge["role"] == "concerns":
                other = next(end for end in endpoints(edge) if end != origin)
                if other["type"] == "task":
                    builder.expect(ref("relationships", edge["id"], ctx.project_id), edge)
                    wanted.add(other["id"])
    for task_id in sorted(wanted):
        task = uow.repository("tasks", project_id=ctx.project_id).get(task_id)
        if task is None:
            raise DomainError("not_found", "Task does not exist in this scope")
        builder.expect(ref("tasks", task_id, ctx.project_id), task)
        create_edge(builder, item, {"type": "task", "id": task_id}, "concerns", operation_name="relationships_create")
