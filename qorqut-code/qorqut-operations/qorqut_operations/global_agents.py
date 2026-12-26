from __future__ import annotations

import json

from qorqut_operations.contracts import plain
from qorqut_operations.project_lifecycle import active_project_ids
from qorqut_operations.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE, SESSION_ROLE, WATCHER_ROLE

SUPPORTED_GLOBAL_ROLES = frozenset({LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE, SESSION_ROLE, WATCHER_ROLE})
# Every other global role has one holder.
REPEATABLE_GLOBAL_ROLES = frozenset({SESSION_ROLE})

_REGISTERED = ("SELECT a.agent_id, a.revision, a.status, a.profile_json, p.kind, p.active "
               "FROM agent_profiles a JOIN principals p ON p.id=a.agent_id WHERE ")


def current_global_data(profile) -> dict | None:
    """The decoded profile (JSON text or a mapping), or None unless it is a valid one of a current global agent."""
    try:
        data = json.loads(profile) if isinstance(profile, (str, bytes, bytearray)) else plain(profile)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    role, scope = data.get("role"), data.get("scope")
    if data.get("status") != "active" or not isinstance(role, dict) or not isinstance(scope, dict):
        return None
    role_id, granted = role.get("id"), scope.get("global_capabilities", [])
    valid = (isinstance(role_id, str) and role_id in SUPPORTED_GLOBAL_ROLES and scope.get("kind") == "ecosystem"
             and isinstance(granted, list) and all(isinstance(name, str) for name in granted))
    return data if valid else None


def current_global_row(row) -> dict | None:
    """``row`` is an ``agent_profiles`` row joined with its principal's ``kind`` and ``active``."""
    current = row is not None and row["status"] == "active" and row["kind"] == "agent" and row["active"] == 1
    return current_global_data(row["profile_json"]) if current else None


def global_profile(connection, agent_id) -> dict | None:
    row = connection.execute(_REGISTERED + "a.agent_id=?", (agent_id,)).fetchone() if agent_id else None
    profile = current_global_row(row)
    return profile and {"agent_id": row["agent_id"], "revision": row["revision"], "profile": profile}


def _role(connection, agent_id):
    found = global_profile(connection, agent_id)
    return found and found["profile"]["role"]["id"]


def _configured_coordinator(connection):
    found = connection.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()
    return found and found[0]


def is_global_agent(connection, agent_id) -> bool:
    return _role(connection, agent_id) is not None


def is_coordinator(connection, principal_id) -> bool:
    return _role(connection, principal_id) == ORDUBASHY_ROLE and _configured_coordinator(connection) == principal_id


def watched_coordinator(connection, principal_id) -> str | None:
    """The coordinator whose private reads the Watcher shares; None for every other caller."""
    coordinator = _configured_coordinator(connection) if _role(connection, principal_id) == WATCHER_ROLE else None
    return coordinator if is_coordinator(connection, coordinator) else None


def global_agent_ids(connection) -> list[str]:
    rows = connection.execute(_REGISTERED + "a.status='active' ORDER BY a.agent_id")
    return [row["agent_id"] for row in rows if current_global_row(row)]


def effective_project_ids(connection, agent_id) -> frozenset:
    return active_project_ids(connection) if is_global_agent(connection, agent_id) else frozenset()
