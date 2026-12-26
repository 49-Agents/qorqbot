from __future__ import annotations

from collections import namedtuple
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

OwnerInputOutcome = namedtuple("OwnerInputOutcome", "status reason receipt", defaults=(None,))

PROVIDERS = ("claude", "codex")
RUNTIME_PROVIDERS = {"claude-code": "claude", "codex": "codex"}
PROVIDER_RUNTIMES = {provider: runtime for runtime, provider in RUNTIME_PROVIDERS.items()}

# ``codex_queue`` is only in rows of earlier installations; nothing writes it now.
TRANSPORTS = ("terminal", "codex_queue", "managed")

MANAGED_MENU_COMMANDS = frozenset(
    "/model /resume /cost /usage /status /context /permissions /mcp /memory /agents /config /doctor /help /clear".split())

# The owner's side or a system notice; who sent it is its ``principal_id`` (``store.sender_of``): a message of Ordubashy's to a
# session is of the owner's side and names Ordubashy. Never inferred from the transcript, which records every input as a user turn.
ORIGIN_OWNER, ORIGIN_SYSTEM = "owner", "system"
TYPE_CHAT, TYPE_TELEGRAM, TYPE_BROADCAST, TYPE_DIRECT = "chat", "telegram", "broadcast", "direct_message"
TYPE_NUDGE, TYPE_RECOVERY = "inbox_nudge", "bootstrap_recovery"
INPUT_TYPES = {**dict.fromkeys((TYPE_CHAT, TYPE_TELEGRAM, TYPE_BROADCAST, TYPE_DIRECT), ORIGIN_OWNER),
               **dict.fromkeys((TYPE_NUDGE, TYPE_RECOVERY), ORIGIN_SYSTEM)}
# Marker ids with this prefix make the host's activity hook count the turn as a message turn.
MESSAGE_MARKER_PREFIX = "message-"

STATE_WAITING, STATE_SUBMITTING = "waiting", "submitting"
# ``uncertain`` may have reached the session; ``failed`` and ``undelivered`` were certainly not typed.
FINAL_STATES = STATE_SUBMITTED, STATE_UNCERTAIN, STATE_FAILED, STATE_UNDELIVERED = (
    "submitted", "uncertain", "failed", "undelivered")
RESULT_DEFERRED, RESULT_REJECTED = "deferred", "rejected"

MAX_TEXT_CHARS = 17000


def managed_menu_command(text: str) -> str | None:
    """The command in ``text`` that needs a terminal's menu; ``/model NAME`` does not."""
    first, *rest = text.split() or [""]
    first = first.lower()
    return first if first in MANAGED_MENU_COMMANDS and not (first == "/model" and rest) else None


def parse_time(text) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None


def aware_time(text) -> datetime | None:
    value = parse_time(text)
    return value if value and value.tzinfo else None


class NativeChatError(Exception):
    def __init__(self, code: str, message: str = ""):
        self.code, self.message = code, message or code
        super().__init__(self.message)


@dataclass(frozen=True)
class SessionBinding:
    id: str
    agent_id: str
    provider: str
    conversation_id: str
    generation: int  # per agent; advances with a new conversation or a new process
    transport: str
    process_pid: int
    process_started: str
    owner: str | None = None
    transcript_path: str | None = None

    @property
    def lineage(self) -> tuple[str, str, str]:
        return self.agent_id, self.provider, self.conversation_id

    def public(self) -> dict[str, Any]:
        shown = ("agent_id", "provider", "conversation_id", "generation", "transport")
        return {"binding_id": self.id, **{name: getattr(self, name) for name in shown}}


@dataclass(frozen=True)
class InputRequest:
    """``body`` is what the owner sees when it differs from the typed ``text``. ``wait`` keeps the input until the session is
    ready. The text of a ``sensitive`` input is never stored."""

    agent_id: str
    input_type: str
    source_key: str
    text: str
    body: str | None = None
    wait: bool = False
    principal_id: str | None = None
    expected_binding: str | None = None
    sensitive: bool = False
    steer: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def origin(self) -> str:
        return INPUT_TYPES[self.input_type]


@dataclass(frozen=True)
class InputResult:
    state: str
    input_id: str | None = None
    binding: SessionBinding | None = None
    origin: str | None = None
    input_type: str | None = None
    reason: str | None = None
    evidence: Mapping[str, Any] = field(default_factory=dict)
    created: bool = True  # False for an idempotent replay
    marker: str | None = None

    @property
    def delivered(self) -> bool:
        return self.state == STATE_SUBMITTED

    def public(self) -> dict[str, Any]:
        shown = {name: getattr(self, name) for name in ("input_id", "state", "reason", "origin", "input_type")}
        return {**shown, "binding": self.binding and self.binding.public(), "evidence": dict(self.evidence),
                "created": self.created}
