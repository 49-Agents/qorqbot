"""Persistent session records and the updates delivered to their manager."""

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'sessions'
SESSIONS = 'sessions'
UPDATES = 'session_updates'
INDEXES = ('sessions_state_created', 'session_updates_session_created', 'session_updates_unread')

SCHEMA = (
    '''CREATE TABLE sessions (
 id TEXT PRIMARY KEY REFERENCES agent_profiles(agent_id),
 type TEXT NOT NULL,
 title TEXT NOT NULL,
 manager_id TEXT NOT NULL REFERENCES principals(id),
 state TEXT NOT NULL CHECK(state IN ('queued','starting','running','waiting','ended','crashed')),
 task_ids_json TEXT NOT NULL CHECK(json_valid(task_ids_json) AND json_type(task_ids_json)='array'),
 workflow_ref TEXT,
 arguments_json TEXT NOT NULL CHECK(json_valid(arguments_json) AND json_type(arguments_json)='object'),
 toolkits_json TEXT NOT NULL CHECK(json_valid(toolkits_json) AND json_type(toolkits_json)='array'),
 client TEXT NOT NULL CHECK(client IN ('claude','codex')),
 model TEXT NOT NULL,
 effort TEXT,
 schedule_id TEXT REFERENCES schedules(id),
 folder TEXT NOT NULL,
 uses_browser INTEGER NOT NULL DEFAULT 0 CHECK(uses_browser IN (0,1)),
 created_at TEXT NOT NULL,
 started_at TEXT,
 ended_at TEXT,
 end_reason TEXT,
 turn_seen_at TEXT,
 resume_text TEXT
)''',
    'CREATE INDEX sessions_state_created ON sessions(state, created_at, id)',
    '''CREATE TABLE session_updates (
 id TEXT PRIMARY KEY,
 session_id TEXT NOT NULL REFERENCES sessions(id),
 kind TEXT NOT NULL CHECK(kind IN ('done','question','blocked','reply','crashed')),
 text TEXT NOT NULL,
 output_json TEXT CHECK(output_json IS NULL OR json_valid(output_json)),
 event_id INTEGER,
 created_at TEXT NOT NULL,
 read_at TEXT
)''',
    'CREATE INDEX session_updates_session_created ON session_updates(session_id, created_at, id)',
    'CREATE INDEX session_updates_unread ON session_updates(read_at, created_at, id)',
)


def storage_contribution() -> StorageContribution:
    plain = TableSpec(('id',), mutable=True, revision_column=None)
    return StorageContribution(OWNER, {SESSIONS: plain, UPDATES: plain}, schema=SCHEMA)
