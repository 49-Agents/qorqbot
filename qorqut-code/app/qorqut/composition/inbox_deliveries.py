from .stores import store

OWNER = "inbox-deliveries"
TABLE = "inbox_conversation_deliveries"
SCHEMA = ("""CREATE TABLE inbox_conversation_deliveries (
    agent_id TEXT NOT NULL REFERENCES agent_profiles(agent_id),
    conversation_id TEXT NOT NULL CHECK(length(conversation_id) BETWEEN 1 AND 200),
    event_id TEXT NOT NULL,
    source_version INTEGER,
    state TEXT NOT NULL,
    delivered_at TEXT NOT NULL,
    PRIMARY KEY(agent_id, conversation_id, event_id)
)""",)

storage_contribution = store(OWNER, TABLE, ("agent_id", "conversation_id", "event_id"), SCHEMA)
