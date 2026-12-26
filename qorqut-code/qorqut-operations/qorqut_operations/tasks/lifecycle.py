"""Rules checked where a Task is written, most of them only for agents that write work Tasks, those of the type ``task``."""

from __future__ import annotations

from datetime import datetime, timedelta

from qorqut_operations.application.plans import rows
from .schema import CLOSED_STATES
from .types import attributes, require, state_key

PARKED = ("waiting", "blocked")
STALLED_AFTER = timedelta(days=1)
CASCADE_LIMIT = 200
CHILD_LIMIT = 10
# Arguments of the Task operations. The descriptions are literal, as in ``types``.
OWNER_REQUESTED = {"type": "boolean", "description": (
    f"true only when the owner asked for more than {CHILD_LIMIT} separate open Tasks under this parent. Without it an agent "
    "cannot add one: a list of targets is kept as rows of a table (crm_entries_add or tables_*), one row each, and the work "
    "on the list is a single Task.")}
ALLOW_DUPLICATE = {"type": "boolean", "description": (
    "Create the Task although an open Task with the same title already exists under the same parent. Only when it is separate "
    "work; otherwise update the existing Task.")}
CHILDREN = {"enum": ["close"], "description": (
    "close: every open work Task under this one is closed with it, in the same state. Without it, an agent cannot close a Task "
    "that still has open work beneath it.")}
RESULT = {"type": "string", "minLength": 1, "maxLength": 1000, "description": (
    "The outcome in one plain sentence for the owner, at most 240 characters. It becomes the Task's status line and, when no "
    "note is given, the closing comment, so nothing else needs to repeat it.")}


def work(task) -> bool:
    return attributes(task)["task_type"] == "task"


def _open_work(task):
    return task["status"] not in CLOSED_STATES and not task.get("archived") and work(task)


def _instant(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def stalled(task, now: str) -> bool:
    return task["status"] == "working" and work(task) and _instant(task["updated_at"]) < _instant(now) - STALLED_AFTER


def _beneath(tasks, task_id):
    """The open work at any depth below the Task, nearest first."""
    children = {}
    for task in sorted(tasks, key=lambda task: (task["created_at"], task["id"])):
        children.setdefault(task["parent_id"], []).append(task)
    below = children.pop(task_id, [])
    for task in below:  # grows as the loop goes down
        below += children.pop(task["id"], ())
    return [task for task in below if _open_work(task)]


def check(ctx, uow, arguments, before, current, *, at, blocked_by=()) -> list[dict]:
    """Refuses a write made ``at`` this time that breaks a rule. Returns the open work that closes together with the Task.
    A snooze that has passed was woken once already and brings nobody back."""
    was, now, parent_id = before and before["status"], current["status"], current.get("parent_id")
    agent, cascade = ctx.principal_kind == "agent", arguments.get("children") == "close"

    def open_under(parent):
        return [task for task in rows(uow, "tasks", ctx.project_id)
                if task["parent_id"] == parent and task["id"] != current["id"] and _open_work(task)]

    if agent and work(current):
        require(now not in PARKED or was == now or (current.get("snoozed_until") or "") > at or current.get("due")
                or now == "blocked" and blocked_by,
                f"A {now} Task needs the time you come back to it: set snoozed_until or due in the same write"
                + (", or name the Task it waits on in blocked_by" if now == "blocked" else ""))
        if parent_id and now not in CLOSED_STATES and (before or {}).get("parent_id") != parent_id:
            parent = uow.repository("tasks", project_id=ctx.project_id).get(parent_id)
            require(not parent or parent["status"] not in CLOSED_STATES,
                    "The parent Task is closed. Reopen it, choose an open parent, or leave this Task without a parent")
            if not arguments.get("owner_requested"):
                siblings = len(open_under(parent_id))
                require(siblings < CHILD_LIMIT, f"{siblings} open Tasks already sit under this parent. A list of targets belongs in a "
                        "table, one row each (crm_entries_add or tables_*), with one Task for the work on the list. Pass "
                        "owner_requested: true only if the owner asked for separate Tasks",
                        details={"parent_id": parent_id, "open_children": siblings})
        if before is None and not arguments.get("allow_duplicate"):
            title = state_key(current["title"])
            for twin in open_under(parent_id):
                require(state_key(twin["title"]) != title, "An open Task with this title already exists here. Update it, or pass "
                        "allow_duplicate: true if this is separate work", details={"existing_task_id": twin["id"]})
    if before is None or now not in CLOSED_STATES or was in CLOSED_STATES:
        return []
    if cascade:
        below = _beneath(rows(uow, "tasks", ctx.project_id), current["id"])
        require(len(below) <= CASCADE_LIMIT, f"More than {CASCADE_LIMIT} open Tasks sit under this one; close them in parts")
        return below
    below = open_under(current["id"]) if agent else []
    require(not below, f"{len(below)} open Task{'s' if len(below) != 1 else ''} sit under this one. Close with tasks_complete and "
            "children: close to close them with it, or move them to another parent first",
            details={"open_child_ids": [task["id"] for task in below[:20]]})
    return []


def closed_values(status, at) -> dict:
    """The change of a Task that closes with its parent."""
    return {"status": status, "updated_at": at, **({"latest_completed_at": at} if status == "done" else {})}


def closed_at(uow, row):
    """When the Task last came to its closed state, or None."""
    if row["status"] != "cancelled":
        return row.get("latest_completed_at") if row["status"] == "done" else None
    move = uow.connection.execute(
        "SELECT json_extract(change_json,'$.to'),created_at FROM thread_messages WHERE project_id IS ? AND item_type='task' "
        "AND item_id=? AND kind='system' AND json_extract(change_json,'$.to') IS NOT NULL "
        "ORDER BY created_at DESC,rowid DESC LIMIT 1", (row["project_id"], row["id"])).fetchone()
    return move[1] if move and move[0] == "cancelled" else None
