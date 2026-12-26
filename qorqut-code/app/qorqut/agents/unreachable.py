from __future__ import annotations

from qorqut_operations.discussion.events import emit_event

from qorqut.management.identity import configured_ordubashy

REPAIR = ("For a session: stop it and start a new one with a brief that carries the work forward. The Watcher and the "
          "Learning Applier start fresh on their next run; tell the owner if this repeats.")


def context_blocked(uow, agent_id: str) -> None:
    """Call once, in the transaction that blocks the agent; Ordubashy is not told of his own block."""
    coordinator = configured_ordubashy(uow)
    if coordinator in (None, agent_id):
        return
    row = uow.connection.execute("SELECT name,revision FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
    emit_event(uow, event_type="context_blocked", source_type="agent_profiles", source_id=agent_id,
               source_revision=row["revision"], project_id=None, actor_id=None, required=[coordinator],
               summary=f"{row['name']} is stopped: its input is too large for its context. {REPAIR}")
