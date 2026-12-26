from __future__ import annotations

import json

from qorqut_operations.global_agents import REPEATABLE_GLOBAL_ROLES, SUPPORTED_GLOBAL_ROLES  # noqa: F401 (re-exported)

SESSION_ROLE = "session"
ORDUBASHY_ROLE = "ordubashy"
LEARNING_APPLIER_ROLE = "learning-applier"
WATCHER_ROLE = "watcher"
WORKER_ROLES = frozenset({LEARNING_APPLIER_ROLE})
WATCHER_REFUSAL = "The Watcher only runs its scheduled watch and receives nothing"
SESSION_REFUSAL = "A session never receives a reminder or a scheduled message"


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


def is_session(connection, agent_id: str) -> bool:
    return stored_role(connection, agent_id) == SESSION_ROLE
