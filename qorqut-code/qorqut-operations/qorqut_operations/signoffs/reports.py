"""The Task that a read-and-acknowledge report is about. The report may name any Task its caller can read, in any scope, and stays in
the scope where it was posted. The link follows the Task to another project; it never makes the Task wait."""

from qorqut_operations.application.plans import UUID, schema
from qorqut_operations.contracts import DomainError
from qorqut_operations.records.locate import ScopeReach
from qorqut_operations.records.references import _bound
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec


def named(**more):
    """The schema of a reference to a record by its id. The project is only a hint, as the id alone finds the record."""
    return schema({**more, "id": {"type": "string", "minLength": 1, "maxLength": 300}, "project_id": {"anyOf": [UUID, {"type": "null"}]}},
                  (*more, "id"))


def clock_triggers(table):
    """A change of these rows is one that the readers of Signoffs have to see."""
    return tuple(f"CREATE TRIGGER {table}_{event} AFTER {event.upper()} ON {table} "
                 "BEGIN UPDATE change_sequences SET value=value+1 WHERE name='signoffs'; END" for event in ("insert", "delete", "update"))


TABLE = "signoff_report_tasks"
REPORT_TASK = named()
SCHEMA = (
    """CREATE TABLE signoff_report_tasks (
 signoff_id TEXT PRIMARY KEY REFERENCES signoffs(id),
 task_id TEXT NOT NULL CHECK(length(task_id) BETWEEN 1 AND 300),
 task_project_id TEXT REFERENCES projects(id),
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL
)""",
    "CREATE INDEX signoff_report_tasks_task ON signoff_report_tasks(task_id,task_project_id)",
    *clock_triggers(TABLE),
)


def storage_contribution():
    return StorageContribution("signoff-report-tasks", {TABLE: TableSpec(("signoff_id",))}, schema=SCHEMA)


class ReportTasks:
    def __init__(self, service):
        self.service = service

    def check(self, ctx, task, uow):
        """The ``{id, project_id}`` of the Task that ``task`` names, or a refusal when the caller may not read it. ``ctx`` is the
        caller's own, not one of the report's scope."""
        places = self.places(ctx, task["id"], uow)
        chosen = [place for place in places if place["project_id"] == task.get("project_id")] or places
        if not chosen or len(chosen) > 1:
            raise self.unresolved(task["id"], places)
        return {name: chosen[0][name] for name in ("id", "project_id")}

    def places(self, ctx, identity, uow):
        return [dict(row) for row in uow.connection.execute(
            "SELECT t.id, t.project_id, p.name, p.slug FROM tasks t LEFT JOIN projects p ON p.id=t.project_id "
            "WHERE t.id=? AND t.archived=0 ORDER BY t.project_id IS NOT NULL, t.project_id", (identity,)).fetchall()
            if self.readable(ctx, row["project_id"], uow)]

    def readable(self, ctx, project_id, uow):
        if ctx is None:
            return False
        app = self.service.app
        bound, only = _bound(app, ctx, uow)
        return (not bound or project_id == only) and ScopeReach(app, ctx, uow, "tasks_get").can_read(project_id)

    @staticmethod
    def unresolved(identity, places):
        if not places:
            return DomainError("validation_error", "That Task does not exist or you may not read it; name an existing Task you may read")
        listed = ", ".join(sorted(f"project {place['project_id']} ({place['name'] or place['slug']})" if place["project_id"] else "Global"
                                  for place in places))
        return DomainError("validation_error", f"The Task id {identity} names more than one Task you may read: {listed}. "
                           "Name the one you mean with report_task.project_id")

    def find(self, signoff_id, uow):
        row = uow.connection.execute("SELECT * FROM signoff_report_tasks WHERE signoff_id=?", (signoff_id,)).fetchone()
        return row and dict(row)

    def link(self, ctx, signoff_id, task, uow):
        uow.connection.execute(
            "INSERT INTO signoff_report_tasks(signoff_id,task_id,task_project_id,created_by,created_at) VALUES(?,?,?,?,?)",
            (signoff_id, task["id"], task["project_id"], ctx.principal_id, self.service.clock()))

    def view(self, ctx, row, uow):
        """The Task of the report ``row`` or None. Its title is only for a reader who may read the Task where it is now."""
        link = self.find(row["id"], uow)
        if not link:
            return None
        place = link["task_project_id"], link["task_id"]
        task = uow.connection.execute("SELECT title FROM tasks WHERE project_id IS ? AND id=?", place).fetchone()
        return {"type": "task", "id": place[1], "project_id": place[0],
                "title": task["title"] if task and self.shown(ctx, row, link, uow) else None}

    def shown(self, ctx, row, link, uow):
        """A delivery without a known reader (``ctx`` is None) shows the titles of the report's own scope."""
        project_id = link["task_project_id"]
        return project_id == row["review_project_id"] if ctx is None else self.readable(ctx, project_id, uow)
