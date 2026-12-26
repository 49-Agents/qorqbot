from __future__ import annotations

import re

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.contracts import DomainError
from qorqut_operations.records.locate import ScopeReach, marks, namespace
from .relocation import moved_location
from .scope import global_tasks_allowed, task_namespace

# Ends the description of every operation that has ``TaskLookup`` as its ``locate_scope``.
LOCATED = instruction_text('operations-pass-task-id-alone-its-project-is-found')
SHORT_ID = re.compile(r"[0-9a-f-]{6,}")
MAXIMUM_ROWS = 50


class Reach(ScopeReach):
    def __init__(self, tasks, ctx, uow):
        super().__init__(tasks.application, ctx, uow, "tasks_get")
        self.global_tasks = ctx.owner_session_project_id is None and global_tasks_allowed(ctx, uow)

    def rows(self, test, value):
        """The Tasks in the caller's scopes, readable or not, Global first."""
        return self.uow.connection.execute(
            f"SELECT project_id, id, title FROM tasks WHERE {test} AND (project_id IN {marks(self.names)}"
            f"{' OR project_id IS NULL' if self.global_tasks else ''}) ORDER BY project_id IS NOT NULL, project_id, id LIMIT ?",
            (value, *self.names, MAXIMUM_ROWS)).fetchall()

    def view(self, row):
        return {"project_id": row["project_id"], "project_name": self.name(row["project_id"]), "title": row["title"]}


class TaskLookup:
    """The ``locate_scope`` of the operations that name a Task by ``task_id``. It looks only where the caller may read Tasks, and it
    refuses with the place of a Task that is not in the selected scope, or with the full id of a shortened one."""

    def __init__(self, tasks):
        self.tasks = tasks

    def __call__(self, ctx, arguments, uow):
        task_id = arguments.get("task_id")
        if not isinstance(task_id, str):
            return arguments, None
        reach = Reach(self.tasks, ctx, uow)
        if ctx.project_id is not None or "scope" in arguments:
            return self.selected(ctx, arguments, task_id, reach, uow), None
        found, task_id = self.exact(reach, task_id)
        if not found:
            self.suggest(reach, task_id)
        return {**arguments, "task_id": task_id}, namespace(found[0]["project_id"]) if found else None

    def selected(self, ctx, arguments, task_id, reach, uow):
        here = None if task_namespace(ctx, arguments) == "global" else ctx.project_id
        if here is None and arguments.get("scope") == "project":
            return arguments  # the operation refuses it
        for candidate in dict.fromkeys((task_id, task_id.lower())):
            if uow.connection.execute("SELECT 1 FROM tasks WHERE project_id IS ? AND id=?", (here, candidate)).fetchone():
                return {**arguments, "task_id": candidate}
        if moved_location(uow, here, task_id) is not None:
            return arguments  # the operation answers ``record_moved``
        found, task_id = self.exact(reach, task_id)
        if found:
            view = reach.view(found[0])
            raise DomainError("not_found", f"Task is not in the selected scope; it is in {view['project_name']}. "
                              "Call again without project_id and scope, or select that scope", details={"task": {"id": task_id, **view}})
        self.suggest(reach, task_id)
        return arguments

    def find(self, ctx, uow, task_id):
        """The id as stored, and a view of each place where the caller may read a Task with it."""
        reach = Reach(self.tasks, ctx, uow)
        found, task_id = self.exact(reach, task_id)
        return task_id, [reach.view(row) for row in found]

    @staticmethod
    def exact(reach, task_id):
        """The readable Tasks with this id, or else with it in lower case, and the id that they have."""
        for candidate in dict.fromkeys((task_id, task_id.lower())):
            found = [row for row in reach.rows("id = ?", candidate) if reach.can_read(row["project_id"])]
            if found:
                return found, candidate
        return [], task_id

    @staticmethod
    def suggest(reach, task_id):
        """Refuses the start of exactly one readable id."""
        prefix = task_id.lower()
        rows = reach.rows("id GLOB ?", prefix + "*") if SHORT_ID.fullmatch(prefix) else []
        found = [row for row in rows if reach.can_read(row["project_id"])]
        if len(rows) < MAXIMUM_ROWS and len(found) == 1:
            raise DomainError("not_found", "Task does not exist in this scope. The id given is only the start of a task id: "
                              "call again with the full id in details.did_you_mean",
                              details={"did_you_mean": {"id": found[0]["id"], **reach.view(found[0])}})
