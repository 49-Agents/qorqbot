from .stores import store

OWNER = "calendar-event-tasks"
TABLE = "calendar_event_tasks"
SCHEMA = ("""CREATE TABLE calendar_event_tasks (
    connection_id TEXT NOT NULL,
    calendar_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    created_by TEXT NOT NULL REFERENCES principals(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY(connection_id, calendar_id, event_id)
)""",)

storage_contribution = store(OWNER, TABLE, ("connection_id", "calendar_id", "event_id"), SCHEMA)
