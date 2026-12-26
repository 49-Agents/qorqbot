from .stores import store

OWNER = "outbound-attempts"
TABLE = "outbound_attempts"
SCHEMA = ("""CREATE TABLE outbound_attempts (
    id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    target TEXT NOT NULL,
    operation TEXT NOT NULL,
    request_key TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('in_flight','unknown','succeeded','failed')),
    principal_id TEXT NOT NULL REFERENCES principals(id),
    task_id TEXT,
    provider_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(channel, request_key)
)""",)

storage_contribution = store(OWNER, TABLE, ("id",), SCHEMA)
