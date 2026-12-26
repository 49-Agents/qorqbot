from .ports import NOTE_REFS, task_ports

# Tasks no snooze defers now: bind the current UTC timestamp to the one placeholder; the Task row is aliased ``t``.
ACTIVE_SQL = "(t.snoozed_until IS NULL OR t.snoozed_until<=?)"

__all__ = ["ACTIVE_SQL", "NOTE_REFS", "task_ports"]
