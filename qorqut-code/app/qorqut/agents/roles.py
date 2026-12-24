"""Role identifiers of the global-only operating model."""

from __future__ import annotations

import json

from qorqut_operations.global_agents import REPEATABLE_GLOBAL_ROLES, SUPPORTED_GLOBAL_ROLES

SESSION_ROLE = "session"
ORDUBASHY_ROLE = "ordubashy"
LEARNING_APPLIER_ROLE = "learning-applier"
# The read-only hourly watcher (docs/WATCHER.md).
WATCHER_ROLE = "watcher"
# The roles that count as a worker: the note tools are always theirs, and each reads the owner's messages to itself.
WORKER_ROLES = frozenset({LEARNING_APPLIER_ROLE})
# Why a reminder or a message addressed to the Watcher is refused.
WATCHER_REFUSAL = "The Watcher only runs its scheduled watch and receives nothing"
SESSION_REFUSAL = "A session never receives a reminder or a scheduled message"

# SUPPORTED_GLOBAL_ROLES, the only roles an active profile may hold (one ecosystem registration
# per role except the repeatable REPEATABLE_GLOBAL_ROLES), is owned by the shared Operations eligibility authority and
# re-exported here for host consumers.


def profile_role(row) -> str | None:
    value = row["profile_json"]
    data = json.loads(value) if isinstance(value, str) else value
    return (data.get("role") or {}).get("id") if isinstance(data, dict) else None


def is_watcher(connection, agent_id: str) -> bool:
    """Whether this agent is the Watcher, by its stored role. No inbox event, reminder or message wakes or reaches it."""
    row = connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
    return row is not None and profile_role(row) == WATCHER_ROLE


def is_session(connection, agent_id: str) -> bool:
    """Whether this agent is a session (an on-demand run): scheduled messages and reminders never reach one."""
    row = connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
    return row is not None and profile_role(row) == SESSION_ROLE
