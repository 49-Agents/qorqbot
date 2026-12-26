from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Protocol

from qorqut_operations.contracts import DomainError, canonical_hash, plain

# How a session is reached: its registered terminal, a shared Codex server, or the headless Claude of a managed runtime host.
TRANSPORTS = ("terminal", "codex_queue", "managed")

# An attempt is ``prepared`` until its transport reports. ``submitted``: the notice was sent, whether or not anyone read it.
# ``uncertain``: it may have arrived. The others say that it did not: the session was not ready, the transport refused or does not
# support the session, or the reservation was cancelled.
PREPARED, SUBMITTED, UNCERTAIN = "prepared", "submitted", "uncertain"
DEFERRED, FAILED, UNAVAILABLE, STALE = "deferred", "failed", "unavailable", "stale"
ATTEMPT_STATES = (PREPARED, SUBMITTED, UNCERTAIN, DEFERRED, FAILED, UNAVAILABLE, STALE)
# What a transport can report, and whether the notice reached the session by it.
EFFECT = {SUBMITTED: "submitted", UNCERTAIN: "possible", DEFERRED: "none", FAILED: "none", UNAVAILABLE: "none"}
# Of a need, beside the states above.
IDLE, PENDING = "idle", "pending"


class Visibility(Protocol):
    """What the engine asks its host: what the agent may read now, and what only the host knows about the events."""

    def authorized(self, uow, agent_id: str, events: Sequence[Mapping]) -> set[int]:
        """The ids of those ``inbox_events`` rows that the agent may read now; it leaves out the others and never raises for one."""

    def given(self, uow, agent_id: str, coverage: tuple[str, str], events: Sequence[int]) -> set[int]:
        """The ids, among the given event ids, that the host typed to this conversation (``(provider, conversation id)``) of the agent
        by another route. A notice does not tell it those again; another conversation is told them."""

    def urgent(self, uow, agent_id: str, events: Sequence[Mapping]) -> set[int]:
        """The ids, among the given ``inbox_events`` rows, that the agent should be told at its next safe step, without waiting for the
        spacing between two notices."""


def _binding_text(value, name, limit):
    if not isinstance(value, str) or not value or len(value) > limit or value != value.strip():
        raise DomainError("invalid_binding", f"A session binding needs a plain {name} of up to {limit} characters")


def _count(value, least):
    return type(value) is int and value >= least


def source_key(attempt_id: str) -> str:
    return "inbox-nudge:" + attempt_id


@dataclass(frozen=True)
class Binding:
    binding_id: str
    agent_id: str
    provider: str
    conversation_id: str
    generation: int  # rises with each session of the agent
    transport: str
    process_pid: int
    process_started: str

    def __post_init__(self):
        for value, name, limit in ((self.binding_id, "binding id", 200), (self.agent_id, "agent id", 200),
                                   (self.conversation_id, "conversation id", 256), (self.process_started, "process start", 40)):
            _binding_text(value, name, limit)
        if self.provider not in ("claude", "codex") or self.transport not in TRANSPORTS:
            raise DomainError("invalid_binding", "A session binding names a supported provider and transport")
        if not _count(self.generation, 1) or not _count(self.process_pid, 1):
            raise DomainError("invalid_binding", "A session binding needs a positive generation and process id")

    @classmethod
    def of(cls, value: "Binding | Mapping[str, Any]", agent_id: str | None = None) -> "Binding":
        """``value`` as a binding, which must be one of ``agent_id`` when that is given."""
        if isinstance(value, Mapping) and value.keys() == {item.name for item in fields(cls)}:
            value = cls(**value)
        if not isinstance(value, Binding):
            raise DomainError("invalid_binding", "Supply the complete exact session binding")
        if agent_id not in (None, value.agent_id):
            raise DomainError("invalid_binding", "The session binding belongs to another agent")
        return value

    def public(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def session_key(self) -> str:
        return canonical_hash(self)


@dataclass(frozen=True)
class Observation:
    """What the host saw of the agent. It is stored with the attempt and decides nothing."""

    work: int = 0
    user: int = 0
    working: bool = False

    def __post_init__(self):
        if not _count(self.work, 0) or not _count(self.user, 0) or type(self.working) is not bool:
            raise DomainError("validation_error", "An observation has nonnegative counters and a boolean working flag")

    def public(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Reservation:
    attempt_id: str
    agent_id: str
    cycle: int
    sequence: int
    kind: str
    binding: Binding
    event_ids: tuple[int, ...]

    @property
    def source_key(self) -> str:
        return source_key(self.attempt_id)


@dataclass(frozen=True)
class Waiting:
    """No notice is due. ``not_before`` is the earliest time for the next one, where that is known."""

    reason: str
    not_before: str | None = None
    status: str = PENDING


@dataclass(frozen=True)
class Outcome:
    """A transport's report. ``receipt`` is its evidence and never holds the typed text or a screen."""

    state: str
    reason: str
    receipt: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.state not in EFFECT:
            raise DomainError("invalid_outcome", "Unknown native delivery outcome")
        if not isinstance(self.reason, str) or not 0 < len(self.reason) <= 200:
            raise DomainError("invalid_outcome", "A delivery outcome needs an evidence reason")

    def evidence(self, binding: Binding) -> dict[str, Any]:
        """The report in the one form that is stored and hashed. A receipt that names another effect or session is refused."""
        given, known = plain(self.receipt), {"effect": EFFECT[self.state], "binding": binding.public()}
        if given.get("effect", known["effect"]) != known["effect"]:
            raise DomainError("invalid_outcome", "The receipt effect does not match this outcome")
        if given.get("binding", known["binding"]) != known["binding"]:
            raise DomainError("invalid_outcome", "The receipt belongs to a different exact session")
        return {"state": self.state, "reason": self.reason, "receipt": given | known}
