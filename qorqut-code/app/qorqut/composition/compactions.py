"""An agent's own compactions: one row per compaction, which is also its log entry.

A row is made when a handoff is asked for (``reason`` ``context``: the conversation neared its limit, or ``owner``: the owner
requested it), when the agent files one unasked (``agent``), or when the owner clears a conversation (``clear``). ``request_json``
holds what was known when it was asked for (how full the context was, which conversation) or the clear idempotency key. ``listed_from``
and ``listed_until`` bound the owner's messages the handoff answers for.
``filing_json`` is the handoff as filed, with the Task each note was written to. ``opened_at`` is when the fresh
conversation was started from it, and ``opened_json`` what that conversation was given that the filing did not settle:
the ids of the listed messages it gave no status. ``opened_json`` also names the conversation that was closed (``closed``)
and the fresh one (``session``), which is how Chat finds the conversation before a compaction. A filed row that expired
unopened has ``opened_at``, neither id, and ``expired``.

A recovery from a full context that fails again is kept in the ``opened_json`` of the row that named the failed conversation
(``docs/COMPACTION.md``, "Blocked"): ``blocked`` while the agent is stopped, ``released`` once a fresh attempt began, ``attempt``
(the fresh conversation of a New conversation or ``/clear``) and ``completed`` (the fresh conversation that completed a turn).

The owner's words are not stored here: a filing names each message by its id, and the text is read from its own place
whenever it is shown. Host bookkeeping: never exported to history.
"""
from __future__ import annotations

import json

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = "compactions"
TABLE = "compactions"
INDEX = "compactions_agent"
BLOCK_EXIT = "block_exit"      # the ``cause`` of the recovery that ends a block
BLOCKED_TEXT = ("This agent is stopped: its input is too large for its context. Start a new conversation or send a shorter "
                "message.")

SCHEMA = (
    """CREATE TABLE compactions (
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
)""",
    "CREATE INDEX compactions_agent ON compactions(agent_id, requested_at)",
)


def block_of(connection, agent_id: str) -> dict | None:
    """``{"row", "at", "after", "conversation", ...}`` while the agent is blocked, else None: ``row`` is the id of the row
    that holds the block, ``conversation`` the one that failed, and only an owner item made ``after`` that time ends it."""
    found = connection.execute(
        f"SELECT id, json_extract(opened_json,'$.blocked') AS blocked FROM {TABLE} WHERE agent_id=? "
        "AND json_type(opened_json,'$.blocked')='object' AND json_type(opened_json,'$.released') IS NULL LIMIT 1",
        (agent_id,)).fetchone()
    return {**json.loads(found["blocked"]), "row": found["id"]} if found else None


def storage_contribution() -> StorageContribution:
    return StorageContribution(OWNER, {TABLE: TableSpec(("id",), mutable=True, revision_column=None)}, schema=SCHEMA)
