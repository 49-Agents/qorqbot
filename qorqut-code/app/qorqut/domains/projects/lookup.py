from __future__ import annotations

from qorqut_operations.application.plans import ref
from qorqut_operations.contracts import DomainError, canonical_hash

from . import access


class ProjectLookup:
    """The ``ItemLookup`` of the neutral ``project`` kind; every read passes ``access.guard``."""

    def __init__(self, application):
        self.application = application

    def _row(self, ctx, item, uow):
        identity = access.canonical_reference(dict(item))["id"]
        return access.guard(ctx, self.application, uow, project_id=identity)[1]

    def resource(self, ctx, item, uow):
        if item.get("type") != access.PROJECT_TYPE:
            raise DomainError("not_found", "Project does not exist")
        return "projects", self._row(ctx, item, uow)

    def resolve(self, ctx, item, uow, builder=None, *, allow_busy=False):
        row = self._row(ctx, item, uow)
        if builder:
            builder.expect(ref("projects", row["id"], None), row)
        return {**access.reference(row["id"]), "label": row["name"], "state": None, "revision": row["revision"],
                "resource_type": "projects", "resource_id": row["id"], "subtype": "project",
                "archived": row["archived_at"] is not None, "summary": access.project_view(row)["summary"],
                "project_slug": row["slug"], "project_name": row["name"],
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def relationship_item(self, ctx, item, uow):
        return access.reference(self._row(ctx, item, uow)["id"])

    def fingerprint(self, ctx, item, uow, builder=None):
        view = self.resolve(ctx, item, uow, builder=builder)
        return canonical_hash({name: view[key] for name, key in
                               (("content", "label"), ("summary", "summary"), ("slug", "project_slug"))})

    def candidates(self, ctx, uow, kind=None):
        if kind and kind != access.PROJECT_TYPE:
            return
        for row in uow.connection.execute("SELECT id FROM projects WHERE archived_at IS NULL ORDER BY id"):
            if access.project_participant(ctx, row["id"], uow):
                yield {"type": access.PROJECT_TYPE, "id": row["id"]}
