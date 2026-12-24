"""What the parts of the On-call agent agree on: the session, the gate every call passes, a tool and a feed note.

Nothing here reads, writes or starts anything. ``runtime.py`` implements ``Gate``; ``mcp.py`` serves the ``Tool`` lists the tool
modules return; ``feed.py`` hands ``Note`` objects to ``Gate.note``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Protocol

# The start of every idempotency key On-call sends to a shared route: ``oncall-<session id>-<unique>``. It is how our own
# records tell On-call's acts from the owner's; nothing an agent reads may show it.
KEY_PREFIX = "oncall-"

# The kinds of feed note.
NOTE_OWNER_TEXT = "owner_text"            # the owner wrote to Ordubashy himself: no turn of its own
NOTE_REPLY = "ordubashy_reply"            # Ordubashy's final reply: On-call tells the owner
NOTE_SIGNOFF = "signoff"                  # a new signoff by Ordubashy: On-call tells the owner
SPOKEN_NOTES = frozenset({NOTE_REPLY, NOTE_SIGNOFF})


@dataclass(frozen=True)
class Session:
    id: str
    started_at: str
    model: str
    effort: str
    call: bool = False                    # a live call: spoken, its words told while they are written


@dataclass(frozen=True)
class OwnerMessage:
    """One message the owner typed or said to On-call itself. ``sequence`` only grows within a session."""

    sequence: int
    text: str
    at: str
    during_turn: bool = False             # accepted while a turn was running or waiting: never an answer to a read-back


@dataclass(frozen=True)
class Note:
    """One thing that happened beside the call. ``key`` names it for good, so it is never delivered twice."""

    key: str
    kind: str
    text: str
    at: str


@dataclass(frozen=True)
class Tool:
    """One tool of the On-call MCP server. ``handler(session, arguments)`` returns text or a JSON-ready mapping and raises
    ``DomainError`` for a refusal."""

    name: str
    description: str
    input_schema: Mapping[str, Any]
    handler: Callable[[Session, dict], str | dict]


class Gate(Protocol):
    def require(self, session_id: str) -> Session:
        """The active session, or ``DomainError("session_closed")`` when it is not the active one."""

    def acting(self, session_id: str) -> AbstractContextManager[Session]:
        """``require`` held for the length of one act: Stop waits for the act, and none begins after Stop. ``DomainError``
        while the owner has said something the model has not read. In a call it first waits until the owner has stopped
        speaking; ``DomainError`` when they do not, or said more or interrupted meanwhile."""

    def read_back(self, session_id: str, signoff_id: str, title: str, after: int) -> None:
        """A decision was prepared and will be read back; ``after`` is the newest owner message then. While it waits for
        its answer, notes wait too."""

    def stands(self, session_id: str, signoff_id: str) -> bool:
        """Whether a yes can still answer that read-back: not when the owner spoke over a reply, went on speaking or stopped
        the turn that made it, or a turn for notes came in between."""

    def forget_read_back(self, session_id: str, signoff_id: str) -> None:
        """The decision was made, or the Signoff put aside."""

    def last_owner_message(self, session_id: str) -> OwnerMessage | None:
        """The owner's newest message to On-call. Feed notes are never one."""

    def note(self, session_id: str, note: Note) -> bool:
        """Show a note in the pane and give it to the model: a ``SPOKEN_NOTES`` kind as a turn, joined with others waiting while
        a turn runs; any other kind with the next message. False when its key was already delivered or the session ended."""
