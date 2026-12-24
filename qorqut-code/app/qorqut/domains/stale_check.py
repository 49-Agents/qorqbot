"""What the coordinator is asked after he records a decision, a new goal or an Action: to check the item and everything under it.

When Ordubashy files a decision or a new goal on a Task or a Project, or records
an Action, the result tells him to check that item and everything under it for the work it makes stale: open items in
that item or below it that are no longer needed, or that go against it. Nothing is closed and nothing about the filing
changes: the line is guidance, it rides in the result's ``check_stale`` key, and only the configured coordinator's own
results carry it.

The count beside the line is the open work below the item: Tasks with status open, working, waiting or blocked that are
not archived, in the Project and every subproject below it (archived subprojects skipped), or below the Task through
``parent_id`` in the same namespace. Counting is a query or two; the Tasks themselves never ride in the result.
"""

from __future__ import annotations

from qorqut_operations.projects.hierarchy import descendants

from qorqut.management.identity import configured_ordubashy

# The four states the count follows: unfinished work that can still go against the decision. A done, cancelled or
# needs_input Task is not counted, and neither is one archived off the boards.
OPEN_STATUSES = ("open", "working", "waiting", "blocked")
OPEN = "(" + ",".join("?" for _ in OPEN_STATUSES) + ")"
DECISION, ACTION = "a decision", "an Action"
PROJECT = ('You recorded {what} on Project "{name}". Check now whether any open item in this Project or below it (its '
           'subprojects, their Tasks and subtasks) is stale under it: no longer needed, or going against it. Close or '
           'change those. Open items below it now: {count} Tasks.')
TASK = ('You recorded {what} on Task "{name}". Check now whether this Task or any open subtask below it is stale under '
        'it: no longer needed, or going against it. Close or change those. Open subtasks below it now: {count}.')
GLOBAL = ('You recorded {what} in Global. Check now whether any open Global Task is stale under it: no longer needed, or '
          'going against it. Close or change those. Open Global Tasks now: {count}.')
# Every Task below one Task through ``parent_id`` in its own namespace; UNION stops a damaged store from looping.
BELOW_TASK = f"""WITH RECURSIVE below(id) AS (
    SELECT id FROM tasks WHERE project_id IS ? AND parent_id=?
    UNION
    SELECT t.id FROM tasks t JOIN below ON t.parent_id=below.id WHERE t.project_id IS ?)
SELECT COUNT(*) FROM tasks WHERE project_id IS ? AND archived=0 AND status IN {OPEN} AND id IN (SELECT id FROM below)"""


def open_in_project(connection, project_id) -> int:
    """The open Tasks of a Project and of every subproject below it, archived subprojects skipped."""
    projects = [project_id, *(row["id"] for row in descendants(connection, project_id) if row["archived_at"] is None)]
    marks = ",".join("?" for _ in projects)
    return connection.execute(f"SELECT COUNT(*) FROM tasks WHERE archived=0 AND status IN {OPEN} AND project_id IN ({marks})",
                              (*OPEN_STATUSES, *projects)).fetchone()[0]


def open_below_task(connection, project_id, task_id) -> int:
    """The open Tasks below one Task of the same namespace, at any depth."""
    return connection.execute(BELOW_TASK, (project_id, task_id, project_id, project_id, *OPEN_STATUSES)).fetchone()[0]


def open_global(connection) -> int:
    """The open Global Tasks."""
    return connection.execute(f"SELECT COUNT(*) FROM tasks WHERE project_id IS NULL AND archived=0 AND status IN {OPEN}",
                              OPEN_STATUSES).fetchone()[0]


def line(connection, item, name, *, what=DECISION) -> str:
    """The line for the item the coordinator just recorded on: a Project, a Task, or Global. ``what`` says what he
    recorded (``a decision`` or ``a new goal`` on a timeline, ``an Action``), and ``name`` is the item's title or name."""
    if item["type"] == "project":
        return PROJECT.format(what=what, name=name, count=open_in_project(connection, item["id"]))
    if item["type"] == "task":
        return TASK.format(what=what, name=name, count=open_below_task(connection, item["project_id"], item["id"]))
    return GLOBAL.format(what=what, count=open_global(connection))


def filed_what(changes, filed) -> str | None:
    """The phrase for what a filing wrote: ``a decision``, ``a new goal``, ``a new goal and a decision``, or None.

    A decision is an ``add`` of kind decision, or an ``answer`` filed as one; a new goal is an ``add`` of kind goal. An
    add that only repeated an entry already standing wrote nothing and is listed under ``filed['skipped']``, so a filing
    of repeats alone asks for no check."""
    repeats = [(row["kind"], _same(row["text"])) for row in filed["skipped"]]
    goal = decision = False
    for change in changes:
        if change["action"] == "answer":
            if change["kind"] == "decision":
                decision = True
        elif change["action"] == "add" and change["kind"] in ("decision", "goal"):
            key = (change["kind"], _same(change["text"]))
            if key in repeats:
                repeats.remove(key)
                continue
            if change["kind"] == "goal":
                goal = True
            else:
                decision = True
    if goal and decision:
        return "a new goal and a decision"
    if goal:
        return "a new goal"
    return "a decision" if decision else None


def _same(text):
    return " ".join(text.split()).casefold()


def recorded_item(connection, action):
    """``(item, name)`` of the record an Action was recorded on: its linked Task, else its Project, else Global."""
    row = connection.execute("SELECT json_extract(refs_json,'$.task') AS task FROM action_logs WHERE id=?",
                             (action["action_id"],)).fetchone()
    task_id = row["task"] if row else None
    if task_id:
        task = connection.execute("SELECT project_id, title FROM tasks WHERE id=?", (task_id,)).fetchone()
        if task is not None:
            return {"type": "task", "id": task_id, "project_id": task["project_id"]}, task["title"]
    project_id = action.get("project_id")
    if project_id is None:
        links = [project.get("id") if isinstance(project, dict) else project for project in action.get("projects") or []]
        project_id = links[0] if links else None
    if project_id is None:
        return {"type": "global", "id": "global", "project_id": None}, "Global"
    row = connection.execute("SELECT name FROM projects WHERE id=?", (project_id,)).fetchone()
    return ({"type": "project", "id": project_id, "project_id": project_id}, row["name"]) if row else (None, None)


def action_line(runtime, ctx, action):
    """What the coordinator is told after his own ``actions_record``, or None for anybody else.

    Read-only, after the call's own work: the caller is the configured coordinator in person, and the item is the
    Action's linked Task, else its Project, else Global."""
    with runtime.application.database.read() as uow:
        if ctx.principal_kind != "agent":
            return None
        if configured_ordubashy(uow) != ctx.principal_id:
            return None
        item, name = recorded_item(uow.connection, action)
        return line(uow.connection, item, name, what=ACTION) if item is not None else None


__all__ = ["ACTION", "DECISION", "action_line", "filed_what", "line", "open_below_task", "open_global",
           "open_in_project", "recorded_item"]