from __future__ import annotations

import json

from .stores import statements, store

TABLE = "compactions"
BLOCK_EXIT = "block_exit"
BLOCKED_TEXT = ("This agent is stopped: its input is too large for its context. Start a new conversation or send a shorter "
                "message.")
SCHEMA = statements("""
CREATE TABLE compactions (
    id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
    agent_id TEXT NOT NULL REFERENCES agent_profiles(agent_id),
    reason TEXT NOT NULL CHECK(length(reason) BETWEEN 1 AND 40),
    requested_at TEXT NOT NULL,
    request_json TEXT NOT NULL CHECK(json_valid(request_json)),
    listed_from TEXT NOT NULL,
    listed_until TEXT NOT NULL,
    filed_at TEXT,
    filing_json TEXT CHECK(filing_json IS NULL OR json_valid(filing_json)),
    opened_at TEXT,
    opened_json TEXT CHECK(opened_json IS NULL OR json_valid(opened_json))
)

CREATE INDEX compactions_agent ON compactions(agent_id, requested_at)
""")

storage_contribution = store(TABLE, TABLE, ("id",), SCHEMA)


def block_of(connection, agent_id: str) -> dict | None:
    """The block of a stopped agent; ``row`` is the id of the compaction that holds it."""
    row = connection.execute(
        "SELECT id, json_extract(opened_json,'$.blocked') AS blocked FROM compactions WHERE agent_id=? "
        "AND json_type(opened_json,'$.blocked')='object' AND json_type(opened_json,'$.released') IS NULL LIMIT 1",
        (agent_id,)).fetchone()
    return row and {**json.loads(row["blocked"]), "row": row["id"]}
