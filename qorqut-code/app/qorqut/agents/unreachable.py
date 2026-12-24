"""The one notice that an agent is blocked on a context that stays too large (``docs/COMPACTION.md``, "Blocked").

The coordinator is told once, from the transaction that blocks the agent. Ordubashy's own block is told in his Chat only."""

from __future__ import annotations

from qorqut_operations.discussion.events import emit_event

from qorqut.management.identity import configured_ordubashy

SOURCE_TYPE = "agent_profiles"
CONTEXT_BLOCKED = "context_blocked"
REPAIR = ("For a session: stop it and start a new one with a brief that carries the work forward. The Watcher and the "
          "Learning Applier start fresh on their next run; tell the owner if this repeats.")


def context_blocked(uow, agent_id: str) -> None:
    """Tell Ordubashy, once, that this agent was just blocked."""
    coordinator = configured_ordubashy(uow)
    if coordinator is None or coordinator == agent_id:
        return
    profile = uow.connection.execute("SELECT name,revision FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
    emit_event(uow, project_id=None, source_type=SOURCE_TYPE, source_id=agent_id, source_revision=profile["revision"],
               actor_id=None, event_type=CONTEXT_BLOCKED, required=[coordinator],
               summary=f"{profile['name']} is stopped: its input is too large for its context. {REPAIR}")


__all__ = ["CONTEXT_BLOCKED", "context_blocked"]
