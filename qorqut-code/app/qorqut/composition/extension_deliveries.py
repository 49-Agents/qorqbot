from .stores import statements, store

OWNER = "extension-deliveries"
TABLE = "extension_deliveries"
INDEX = "extension_deliveries_entry"
SCHEMA = statements("""
CREATE TABLE extension_deliveries (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    extension_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    point TEXT NOT NULL CHECK(point IN ('start','owner_message','after_tool','stop','timed')),
    place TEXT NOT NULL CHECK(place IN ('shown','rest_file','in_effect')),
    session_id TEXT,
    turn_id TEXT,
    request_id TEXT,
    native_input_id TEXT,
    text_sha256 TEXT NOT NULL CHECK(length(text_sha256) = 64),
    delivered_at TEXT NOT NULL
)

CREATE INDEX extension_deliveries_entry ON extension_deliveries(agent_id, extension_id, entry_id, point, delivered_at)
""")

storage_contribution = store(OWNER, TABLE, ("id",), SCHEMA, mutable=False)
