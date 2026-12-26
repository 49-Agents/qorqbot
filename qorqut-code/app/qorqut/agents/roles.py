from __future__ import annotations

import json

from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import REPEATABLE_GLOBAL_ROLES, SUPPORTED_GLOBAL_ROLES  # noqa: F401 (re-exported)

SESSION_ROLE = "session"
ORDUBASHY_ROLE = "ordubashy"
LEARNING_APPLIER_ROLE = "learning-applier"
WATCHER_ROLE = "watcher"
WORKER_ROLES = frozenset({LEARNING_APPLIER_ROLE})
WATCHER_REFUSAL = "The Watcher only runs its scheduled watch and receives nothing"
SESSION_REFUSAL = "A session never receives a reminder or a scheduled message"
# Why an agent is refused a change to the Watcher.
WATCHER_FIXED = "The Watcher is fixed. Only the owner can change it."


def profile_role(row) -> str | None:
    profile = row["profile_json"]
    if isinstance(profile, str):
        profile = json.loads(profile)
    return (profile.get("role") or {}).get("id") if isinstance(profile, dict) else None


def stored_role(connection, agent_id):
    """The role in the stored profile, whether or not the agent is active."""
    row = connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
    return None if row is None else profile_role(row)


def is_watcher(connection, agent_id: str) -> bool:
    return stored_role(connection, agent_id) == WATCHER_ROLE


def require_not_watcher(connection, ctx, agent_id: str) -> None:
    """Refuses an agent's change to the Watcher. The owner and the release's own steps keep working."""
    if ctx.principal_kind == "agent" and is_watcher(connection, agent_id):
        raise DomainError("forbidden", WATCHER_FIXED)


def is_session(connection, agent_id: str) -> bool:
    return stored_role(connection, agent_id) == SESSION_ROLE
