from __future__ import annotations

from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import current_global_row
from qorqut_operations.project_lifecycle import active_project_ids, owner_may_act

_JOINED = ("a.agent_id, a.status, a.profile_json, p.kind, p.active FROM agent_profiles a "
           "JOIN principals p ON p.id=a.agent_id WHERE ")


def global_profile_data(row) -> dict | None:
    """The stored profile of an active supported global agent; ``row`` joins its principal's ``kind`` and ``active``."""
    return current_global_row(row)


def current_globals(connection, *, by_name=False):
    """(row, profile data) of every active supported global agent; only ``by_name`` rows have the ``name`` column."""
    name = "a.name, " if by_name else ""
    for row in connection.execute(f"SELECT {name}{_JOINED}a.status='active' ORDER BY {name}a.agent_id"):
        if (data := global_profile_data(row)) is not None:
            yield row, data


def active_global(connection, agent_id: str | None) -> dict | None:
    if not agent_id:
        return None
    return global_profile_data(connection.execute(f"SELECT {_JOINED}a.agent_id=?", (agent_id,)).fetchone())


def active_role_holders(connection, role: str) -> list[str]:
    return [row["agent_id"] for row, data in current_globals(connection) if data["role"]["id"] == role]


def active_role_holder(connection, role: str) -> str | None:
    holders = active_role_holders(connection, role)
    if len(holders) > 1:
        raise DomainError("invalid_configuration", f"More than one active {role} agent is registered")
    return holders[0] if holders else None


def effective_project_ids(connection, agent_id: str | None) -> frozenset[str]:
    return frozenset() if active_global(connection, agent_id) is None else active_project_ids(connection)


def reaches_project(connection, agent_id: str | None, project_id: str | None) -> bool:
    return bool(project_id) and project_id in effective_project_ids(connection, agent_id)


def active_project_participant(connection, project_id: str, principal_id: str | None) -> bool:
    if not (principal_id and project_id):
        return False
    principal = connection.execute("SELECT kind, active FROM principals WHERE id=?", (principal_id,)).fetchone()
    kind = principal and principal["kind"]
    if kind == "agent":
        return reaches_project(connection, principal_id, project_id)
    if kind == "human":
        return owner_may_act(connection, principal_id, project_id)
    return kind == "system" and bool(principal["active"]) and project_id in active_project_ids(connection)
