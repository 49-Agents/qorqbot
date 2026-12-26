"""The agent's selected conversation: its ``native_session_owners`` row, which outlives every session. Only read here."""

from __future__ import annotations

from dataclasses import dataclass
import json

from .contracts import RUNTIME_PROVIDERS

REASON_NO_SELECTION = "selection_required"
REASON_CANDIDATE = "other_conversation"
REASON_PENDING = "registering"

# A live observation is the selected conversation in the adopted process, in another process, or another conversation.
HELD, PENDING, CANDIDATE = "held", "pending", "candidate"


@dataclass(frozen=True)
class Selection:
    agent_id: str
    conversation_id: str
    provider: str | None
    generation: int
    desired_state: str
    binding: dict

    def _text(self, name) -> str | None:
        value = self.binding.get(name)
        return value if isinstance(value, str) else None

    @property
    def revision(self) -> str:
        return f"{self.generation}:{self.provider}:{self.conversation_id}"

    @property
    def owner(self) -> str | None:
        return self._text("owner")

    @property
    def managed(self) -> bool:
        return isinstance(self.binding.get("managed_host"), dict)

    @property
    def pid(self):
        return self.binding.get("pid")

    @property
    def started(self):
        return self.binding.get("started")

    @property
    def runtime(self) -> str | None:
        return self._text("runtime")

    def matches(self, provider: str | None, conversation_id: str | None) -> bool:
        return provider is not None and (provider, conversation_id) == (self.provider, self.conversation_id)

    def matches_observation(self, observation) -> bool:
        return observation is not None and self.matches(observation.provider, observation.conversation_id)

    def holds(self, observation) -> bool:
        """In exactly the adopted process. The row names the client process; a managed observation names its host."""
        if not self.matches_observation(observation) or (observation.pid, observation.started) != (self.pid, self.started):
            return False
        managed = observation.transport == "managed"
        owners = None, f"{observation.pid}:{observation.started}", observation.owner
        return self.owner in owners and (managed or observation.owner is None)

    def relation(self, observation) -> str | None:
        if observation is None:
            return None
        return HELD if self.holds(observation) else PENDING if self.matches_observation(observation) else CANDIDATE

    def public(self, *, terminal: bool = False) -> dict:
        return {"provider": self.provider, "conversation_id": self.conversation_id, "generation": self.generation,
                "revision": self.revision, "transport": "terminal" if terminal else "managed", "desired_state": self.desired_state}


def relation(chosen: "Selection | None", observation) -> str | None:
    if chosen is None:
        return None if observation is None else CANDIDATE
    return chosen.relation(observation)


def selected(conn, agent_id: str) -> Selection | None:
    row = conn.execute("SELECT consumer_id,binding_json,generation,desired_state FROM native_session_owners WHERE agent_id=?",
                       (agent_id,)).fetchone()
    if row is None:
        return None
    try:
        binding = json.loads(row["binding_json"])
    except (TypeError, ValueError):
        binding = None
    binding = binding if isinstance(binding, dict) else {}
    return Selection(agent_id, row["consumer_id"], RUNTIME_PROVIDERS.get(binding.get("runtime")), row["generation"],
                     row["desired_state"], binding)
