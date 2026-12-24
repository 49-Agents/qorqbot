"""Eligibility for an active session using a toolkit selected at its start."""

from .global_scope import active_global
from .roles import SESSION_ROLE


def is_session(connection, agent_id) -> bool:
    data = active_global(connection, agent_id)
    return data is not None and data['role']['id'] == SESSION_ROLE
