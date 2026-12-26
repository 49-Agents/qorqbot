from __future__ import annotations

from qorqut_operations import local_time
from qorqut_operations.application.plans import ref
from qorqut_operations.contracts import DomainError
from qorqut_operations.tags.catalog import distinct_labels
from . import models
from .scope import find, links, reader_scope, visible
from .writer import new_action


class ActionWriteback:
    """Records a confirmed external result as an Action. The operation that applies the plan must ``settle`` it."""

    def __init__(self, *, clock):
        self.clock = clock

    def append_to_plan(self, builder, uow, *, text, tag, refs=None, operation_name=None, source_key=None, occurred_at=None):
        """The planned Action, or the stored one when a retried ``source_key`` already has it."""
        tags = distinct_labels([tag])
        refs = models.named_references(refs or {}, "Activity", float("inf"))
        project_id = builder.ctx.project_id
        if project_id is None:
            raise DomainError("scope_required", "Activity entries belong to a selected project")
        if "task" in refs:
            task = uow.repository("tasks", project_id=project_id).get(refs["task"], required=True)
            builder.expect(ref("tasks", task["id"], project_id), task)
        identity = None
        if source_key is not None:
            identity = models.source_identity(project_id, source_key)
            if existing := uow.repository("action_logs", project_id=project_id).get(identity):
                return existing
        origin = models.origin_for(builder.ctx)
        return new_action(builder, uow, text=models.concise(text) if origin == "automatic" else text, category="project-operational",
                          projects=[project_id], occurrence=local_time.recorded_time(occurred_at or builder.at), origin=origin, refs=refs,
                          tags=tags, operation_name=operation_name, identity=identity)


def linked_action(ctx, uow, identity):
    """The Action as an item of the selected workspace, or None: a project has the Actions linked to it, wherever they are stored, and
    Global has its own that the caller may read."""
    row = find(uow, identity)
    if row is None:
        return None
    row_links = links(uow, identity)
    if ctx.project_id is not None:
        return row if ctx.project_id in row_links else None
    try:
        shown = row["project_id"] is None and visible(reader_scope(ctx, uow), row, row_links)
    except DomainError:
        return None
    return row if shown else None


def linked_action_items(ctx, uow, maximum=20000):
    """Their ids, not yet authorized."""
    selection, values = "action_logs WHERE project_id IS NULL", ()
    if ctx.project_id is not None:
        selection, values = "action_logs JOIN action_projects m ON m.action_id=id WHERE m.project_id=?", (ctx.project_id,)
    found = uow.connection.execute(f"SELECT id FROM {selection} LIMIT ?", (*values, maximum + 1)).fetchall()
    if len(found) > maximum:
        raise DomainError("result_too_large", "Narrow the query period or filters")
    return [identity for identity, in found]
