from qorqut_operations.contracts import new_id

from qorqut.agents.roles import is_session
from . import timing


def close_occurrence(connection, occurrence_id, reason, stamp):
    connection.execute("UPDATE reminder_occurrences SET closed_at=?, close_reason=? WHERE id=? AND close_reason IS NULL",
                       (stamp, reason, occurrence_id))


def claim(connection, reminder_id, slot, now):
    """``(produced_ref, outcome)`` for a slot the schedules engine claimed, inside its write unit; delivery comes later."""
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
