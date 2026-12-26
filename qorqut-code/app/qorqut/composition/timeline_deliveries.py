from .stores import store

SCHEMA = ("""CREATE TABLE timeline_deliveries (
    agent_id TEXT NOT NULL REFERENCES agent_profiles(agent_id),
    conversation_id TEXT NOT NULL CHECK(length(conversation_id) BETWEEN 1 AND 200),
    item_type TEXT NOT NULL CHECK(item_type IN ('task','project','global')),
    item_id TEXT NOT NULL CHECK(length(item_id) BETWEEN 1 AND 300),
    project_id TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL CHECK(revision >= 0),
    delivered_at TEXT NOT NULL,
    PRIMARY KEY(agent_id, conversation_id, item_type, item_id, project_id)
)""",)

storage_contribution = store("timeline-deliveries", "timeline_deliveries",
                             ("agent_id", "conversation_id", "item_type", "item_id", "project_id"), SCHEMA)
