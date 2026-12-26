"""Links from a project to records of any scope. A link gives no access to its target, and the caller has checked that access."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass

from qorqut_operations.application.plans import timestamp, utc_clock
from qorqut_operations.contracts import new_id
from qorqut_operations.errors import DomainError, require
from qorqut_operations.records.locate import namespace
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

SCHEMA = (
    """CREATE TABLE project_item_links (
 id TEXT PRIMARY KEY CHECK(length(id)=36),
 project_id TEXT NOT NULL REFERENCES projects(id),
 target_type TEXT NOT NULL CHECK(length(target_type) BETWEEN 1 AND 64),
 target_id TEXT NOT NULL CHECK(length(target_id) BETWEEN 1 AND 300),
 target_project_id TEXT REFERENCES projects(id),
 target_namespace TEXT NOT NULL CHECK(length(target_namespace) BETWEEN 1 AND 300),
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 UNIQUE(project_id, target_type, target_namespace, target_id)
)""",
    "CREATE INDEX project_item_links_target ON project_item_links(target_type, target_namespace, target_id)",
)
TABLES = {"project_item_links": TableSpec(("project_id", "id"), "project_id")}
IMMUTABLE_FIELDS = {"project_item_links": frozenset({
    "project_id", "target_type", "target_id", "target_project_id", "target_namespace", "created_by", "created_at"})}


def storage_contribution() -> StorageContribution:
    return StorageContribution("project-links", TABLES, immutable_fields=IMMUTABLE_FIELDS, schema=SCHEMA)


def _text(value, maximum=None):
    return isinstance(value, str) and bool(value) and (maximum is None or len(value) <= maximum)


@dataclass(frozen=True)
class ProjectTarget:
    type: str
    id: str
    project_id: str | None  # the target's own; None is Global

    def __post_init__(self):
        for valid, message in ((_text(self.type, 64), "A link target needs a bounded neutral item type"),
                               (_text(self.id, 300), "A link target needs a bounded canonical identity"),
                               (self.project_id is None or _text(self.project_id),
                                "A link target's own scope is a project UUID or NULL for Global")):
            if not valid:
                raise ValueError(message)

    @property
    def namespace(self) -> str:
        return namespace(self.project_id)

    def as_dict(self) -> dict:
        return asdict(self)


def view(row: Mapping) -> dict:
    return {"id": row["id"], "project_id": row["project_id"], "revision": row["revision"],
            "item": {"type": row["target_type"], "id": row["target_id"], "project_id": row["target_project_id"]},
            "target_namespace": row["target_namespace"], "created_by": row["created_by"], "created_at": row["created_at"]}


def _changed(advice, **details):
    return DomainError("revision_conflict", f"The association changed{advice}", **details)


class ProjectItemLinks:
    def __init__(self, application, *, clock=utc_clock):
        self.application, self.clock = application, clock

    @staticmethod
    def _select(uow, condition, *values):
        return [dict(row) for row in uow.connection.execute(f"SELECT * FROM project_item_links WHERE project_id=? {condition}", values)]

    def rows(self, ctx, project_id, uow) -> list[dict]:
        return self._select(uow, "ORDER BY created_at,id", project_id)

    def index(self, ctx, project_id, uow) -> dict[tuple[str, str, str | None], dict]:
        """By the type, id and project id of the target."""
        return {(row["target_type"], row["target_id"], row["target_project_id"]): row for row in self.rows(ctx, project_id, uow)}

    def get(self, ctx, project_id, link_id, uow) -> dict | None:
        return next(iter(self._select(uow, "AND id=?", project_id, link_id)), None)

    def find(self, ctx, project_id, target: ProjectTarget, uow) -> dict | None:
        return next(iter(self._select(uow, "AND target_type=? AND target_namespace=? AND target_id=?", project_id, target.type,
                                      target.namespace, target.id)), None)

    def link(self, ctx, project_id, target: ProjectTarget, uow) -> tuple[dict, bool]:
        """The link, and whether it existed."""
        uow.require_write()
        if existing := self.find(ctx, project_id, target, uow):
            return existing, True
        now = timestamp(self.clock)
        uow.connection.execute(
            "INSERT OR IGNORE INTO project_item_links(id,project_id,target_type,target_id,target_project_id,target_namespace,revision,"
            "created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,1,?,?,?)",
            (new_id(), project_id, target.type, target.id, target.project_id, target.namespace, ctx.principal_id, now, now))
        created = self.find(ctx, project_id, target, uow)
        if created is None:
            raise _changed(" while it was being created; read it again")
        return created, False

    def unlink(self, ctx, project_id, link_id, expected_revision, uow) -> bool:
        uow.require_write()
        require(type(expected_revision) is int and expected_revision >= 1, "expected_revision is required to unlink")
        row = self.get(ctx, project_id, link_id, uow)
        require(row is not None, "No such association in this project", "not_found")
        if row["revision"] != expected_revision:
            raise _changed("; read the project again", current_revision=row["revision"])
        if uow.connection.execute("DELETE FROM project_item_links WHERE project_id=? AND id=? AND revision=?",
                                  (project_id, link_id, expected_revision)).rowcount != 1:
            raise _changed("; read the project again")
        return True
