from __future__ import annotations

from collections.abc import Iterable
import json

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.global_agents import global_profile
from qorqut_operations.project_lifecycle import active_project_ids

SUMMARY_LIMIT = 500


def eligible_agents(uow, project_id, agents: Iterable[str]) -> set[str]:
    """Those of ``agents`` that may be told about a record of the project, or of Global for None."""
    found = {agent: global_profile(uow.connection, agent) for agent in {*agents} if agent}
    current = {agent: entry["profile"]["scope"] for agent, entry in found.items() if entry}
    if project_id is None:
        return {agent for agent, scope in current.items() if scope.get("global_capabilities")}
    return {*current} if current and project_id in active_project_ids(uow.connection) else set()


def emit_event(uow, *, project_id, source_type: str, source_id: str, source_revision, actor_id, event_type: str,
               summary: str, required: Iterable[str] = (), optional: Iterable[str] = (), visibility=None) -> int | None:
    """The id of the new event, or None when nobody receives it. ``required`` are principals it concerns by duty, ``optional``
    those who follow the record; the actor is never told of its own change."""
    uow.require_write()
    if not all(isinstance(name, str) and name for name in (source_type, source_id)):
        raise DomainError("validation_error", "An event names its source record")
    if not isinstance(event_type, str) or not event_type:
        raise DomainError("validation_error", "An event has a type")
    required = {*required}
    agents = sorted(eligible_agents(uow, project_id, (required | {*optional}) - {actor_id}))
    if not agents:
        return None
    event_id = uow.connection.execute(
        "INSERT INTO inbox_events(project_id,source_type,source_id,source_revision,actor_id,event_type,summary,"
        "visibility_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (project_id, source_type, source_id, source_revision, actor_id, event_type,
         " ".join(str(summary).split())[:SUMMARY_LIMIT] or source_type, json.dumps(visibility or {}, sort_keys=True), utc_now())).lastrowid
    uow.connection.executemany("INSERT INTO inbox_deliveries(agent_id,event_id,required) VALUES(?,?,?)",
                               [(agent, event_id, int(agent in required)) for agent in agents])
    return event_id
