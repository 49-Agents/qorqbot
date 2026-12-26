"""Shows the references in stored notes. A note never changes, and its references are relative to the scope it was written in: its
``reference_namespace`` once its Task has moved, before that the scope of the reader. A Task that has moved is shown where it is
now. What the reader may not read is only ``unavailable``."""

from __future__ import annotations

from dataclasses import replace

from qorqut_operations.contracts import DomainError
from . import links
from .relocation import moved_location, scope_of

HIDDEN = links.HIDDEN - {"invalid_principal"}
# Types whose items belong to one scope, so that the view always names it.
SCOPED = {"task", "topic", "material", "table"}
ABSENT = object()  # no Task that the reader can open


class HistoricalReferences:
    place = staticmethod(links.place)

    def __init__(self, operations):
        self.operations = operations

    def show(self, ctx, refs, uow, namespace=None):
        """``namespace`` is the ``reference_namespace`` of the message."""
        valid, origin = (True, ctx.project_id) if namespace is None else scope_of(namespace)
        return [self.one(ctx, item, uow, origin) if valid else {"unavailable": True} for item in refs]

    def one(self, ctx, item, uow, origin):
        try:
            return self._resolved(ctx, item, uow, origin)
        except DomainError as error:
            if error.code not in HIDDEN:
                raise
        location = self._moved(ctx, item["id"], uow, origin) if item["type"] == "task" else ABSENT
        if location is not ABSENT:
            try:
                return self._resolved(ctx, item, uow, location)
            except DomainError:
                pass
        return {"unavailable": True}

    def target(self, ctx, task_id, uow, origin):
        """The scope of the Task that a reference from ``origin`` names, or ABSENT. A Task that is still in ``origin`` is not checked
        for the reader's right to it."""
        if uow.connection.execute("SELECT 1 FROM tasks WHERE project_id IS ? AND id=?", (origin, task_id)).fetchone():
            return origin
        return self._moved(ctx, task_id, uow, origin)

    def _moved(self, ctx, task_id, uow, origin):
        location = moved_location(uow, origin, task_id)
        if location is None:
            return ABSENT
        try:
            links.resolve(self.operations, ctx, {"project_id": location, "task_id": task_id}, uow)
        except DomainError:
            return ABSENT
        return location

    def context(self, ctx, scope, uow):
        """The caller in ``scope`` with the rights of this moment."""
        if scope == ctx.project_id:
            return ctx
        try:
            return self.operations.application.current_context(replace(ctx, project_id=scope, review_project_id=scope), uow)
        except DomainError:
            raise DomainError("not_found", "Reference scope is unavailable") from None

    def _resolved(self, ctx, item, uow, scope):
        selected, operations = self.context(ctx, scope, uow), self.operations
        references, kind = operations.ports.references, item["type"]
        hosted = kind in references.host_types
        view = (references if hosted else operations.items).resolve(selected, item, uow)
        shown = {**item, "label": view["label"], "state": view.get("state")}
        if kind == "material":
            shown["resource_type"] = view["resource_type"]
        if not hosted and (kind in SCOPED or scope != ctx.project_id):
            shown |= self.place(uow, scope)
        return shown
