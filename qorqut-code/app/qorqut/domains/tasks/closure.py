from __future__ import annotations

from qorqut_operations.application.plans import timestamp, utc_clock
from qorqut_operations.tasks.schema import CLOSED_STATES

SEEN = "Seen: the agent wrote this Task from its current state"


def acknowledge_seen(uow, before, actor_id, clock=utc_clock):
    """Acknowledge the actor's pending deliveries up to the revision it wrote from; returns how many. Events that carry a
    comment stay: writing a Task does not show that a message on it was read."""
    if before is None:
        return 0
    seen = before["row"]
    return uow.connection.execute(
        "UPDATE inbox_deliveries SET acknowledged_at=?,outcome=? WHERE acknowledged_at IS NULL AND agent_id=? AND event_id IN "
        "(SELECT id FROM inbox_events WHERE source_type='tasks' AND source_id=? AND project_id IS ? AND source_revision<=? "
        "AND event_type NOT LIKE '%note_added%')",
        (timestamp(clock), SEEN, actor_id, *(seen[name] for name in ("id", "project_id", "revision")))).rowcount


class TaskClosure:
    """The ``TaskOperations.on_change`` hook: what a Task write does to the boards, deliveries, card and reminders about it."""

    def __init__(self, attention, focus_board, reminders):
        self.attention, self.focus_board, self.reminders = attention, focus_board, reminders

    def __call__(self, ctx, uow, before, after, *, carried=False):
        """``carried`` marks a Task closed along with its parent; it changes nothing here."""
        actor, row = ctx.principal_id, after["row"]
        result = {"todo": self.attention.follow_task(uow, before, after, actor), "acknowledged": 0}
        if ctx.principal_kind == "agent":
            result["acknowledged"] = acknowledge_seen(uow, before, actor, self.attention.clock)
        if row["status"] in CLOSED_STATES and not (before and before["row"]["status"] in CLOSED_STATES):
            result["focus_card"] = self.focus_board.release_task(row["project_id"], row["id"], uow)
            result["reminders"] = self.reminders.release_task(uow, row["project_id"], row["id"])
        return result
