"""The reminder side of a claimed schedule slot: one occurrence, superseding an uncleared earlier one.

The schedules engine decides WHEN (a ``message`` schedule whose ``action_ref_json`` names a ``reminder_id``) and calls
``claim`` inside its own write unit. Nothing here selects due reminders and nothing delivers: the reminder pass publishes the
pending occurrence afterwards (``ReminderService.publish_pending``). Plain functions over a connection, so the engine's
handler needs no service instance."""
from qorqut_operations.contracts import new_id

from qorqut.agents.roles import is_session
from . import timing


def close_occurrence(connection, occurrence_id, reason, stamp):
    connection.execute("UPDATE reminder_occurrences SET closed_at=?, close_reason=? WHERE id=? AND close_reason IS NULL",
                       (stamp, reason, occurrence_id))


def claim(connection, reminder_id, slot, now):
    """``(produced_ref, outcome)`` for one claimed slot. The occurrence carries the slot as its ``due_at``, the open earlier
    one is closed ``superseded`` and the reminder row points at the new one. A session recipient gets nothing."""
    row = connection.execute("SELECT * FROM reminders WHERE id=?", (reminder_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"Missing reminder payload {reminder_id}")
    if is_session(connection, row["recipient_id"]):
        return None, "skipped_invalid"
    due, stamp = timing.stamp(slot), timing.stamp(now)
    if row["current_occurrence_id"]:
        close_occurrence(connection, row["current_occurrence_id"], "superseded", stamp)
    occurrence_id = new_id()
    connection.execute(
        "INSERT INTO reminder_occurrences(id,reminder_id,project_id,recipient_id,generation,due_at,created_at) VALUES(?,?,?,?,?,?,?)",
        (occurrence_id, reminder_id, row["project_id"], row["recipient_id"], row["generation"], due, stamp))
    connection.execute("UPDATE reminders SET due_at=?, current_occurrence_id=?, defer_until=NULL WHERE id=?",
                       (due, occurrence_id, reminder_id))
    return {"reminder_id": reminder_id, "occurrence_id": occurrence_id}, "claimed"
