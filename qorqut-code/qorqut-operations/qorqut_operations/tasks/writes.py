from __future__ import annotations

from qorqut_operations.application.plans import apply_records
from qorqut_operations.contracts import plain
from . import events


class TaskWrites:
    """For a plan of another domain that writes Tasks: their followers and threads learn of it as of any Task write."""

    def __init__(self, tasks):
        self.tasks = tasks

    def apply(self, ctx, plan, uow):
        before, comments = {}, {}
        for change in plan.changes:
            table, values = change.resource.resource_type, plain(change.values)
            if table == "tasks" and change.action != "policy_effect":
                task_id = change.resource.resource_id
            elif table == "relationships" and change.action == "insert" and values.get("from_type") == "task":
                task_id = values["from_id"]
            else:
                if table == "thread_messages" and values.get("item_type") == "task":
                    comments.setdefault(values.get("item_id"), []).append(values)
                continue
            if task_id not in before:
                before[task_id] = events.state(uow, ctx.project_id, task_id)
        result = apply_records(ctx, plan, uow)
        for task_id, earlier in before.items():
            if (after := events.state(uow, ctx.project_id, task_id)) is not None:
                self.tasks.announce(ctx, uow, plan, earlier, after, comments.get(task_id, []))
        return result
