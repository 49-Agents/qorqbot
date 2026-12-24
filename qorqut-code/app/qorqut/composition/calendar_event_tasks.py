"""Host-only links from calendar events to their Tasks."""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'calendar-event-tasks'
TABLE = 'calendar_event_tasks'
KEYS = ('connection_id', 'calendar_id', 'event_id')
SCHEMA = ('''CREATE TABLE calendar_event_tasks (
    connection_id TEXT NOT NULL,
    calendar_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    created_by TEXT NOT NULL REFERENCES principals(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY(connection_id, calendar_id, event_id)
)''',)


def storage_contribution() -> StorageContribution:
    return StorageContribution(OWNER, {TABLE: TableSpec(KEYS, mutable=True, revision_column=None)}, schema=SCHEMA)
