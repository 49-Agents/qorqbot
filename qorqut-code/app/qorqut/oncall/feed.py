"""The live feed of an On-call session: what happens beside it, told to it as it appears.

Core calls ``poll`` from its service thread while the session is active. Each call reads what is newer than the cursor and
hands it to ``Gate.note``, which shows it and passes it to the model. The cursor moves only after every note was handed over;
the gate drops a key it has seen, so a call that failed half-way is simply read again.
"""

from __future__ import annotations

from datetime import timezone
import logging
import threading

from .conversation import NOTE, OWNER, REPLY, THREAD, Conversation, cut
from .ports import NOTE_OWNER_TEXT, NOTE_REPLY, NOTE_SIGNOFF, Note

LOG = logging.getLogger(__name__)
# How long Stop waits for a note that is being handed over right now.
STOP_SECONDS = 5


class Feed:
    def __init__(self, parts, gate):
        self.parts, self.gate = parts, gate
        self._polling = threading.Lock()
        # Held for each handover, so none begins once ``stop`` returned. Reentrant: a handover may itself end the session.
        self._handing = threading.RLock()
        self._session = self._cursor = None
        self._failing = False

    def start(self, session, cursor: dict) -> None:
        with self._handing:
            self._session, self._cursor = session, dict(cursor)

    def stop(self) -> None:
        self._session = None
        if self._handing.acquire(timeout=STOP_SECONDS):
            self._handing.release()

    def poll(self) -> None:
        if not self._polling.acquire(blocking=False):
            return
        try:
            with self._handing:
                session, cursor = self._session, self._cursor
            if session is None:
                return
            with self.parts.database.read() as uow:
                items, after = Conversation(self.parts, uow).since(cursor)
            for item in items:
                with self._handing:
                    if self._session is not session:
                        return
                    self.gate.note(session.id, note(item))
            with self._handing:
                if self._session is session:
                    self._cursor = after
            self._failing = False
        except Exception:  # noqa: BLE001 - the service thread goes on; the next call reads the same again
            if not self._failing:
                LOG.warning("The On-call feed could not be read", exc_info=True)
            self._failing = True
        finally:
            self._polling.release()


def note(item) -> Note:
    """One item of the conversation as the sentence the model and the pane see."""
    if item.kind == OWNER:
        kind, text = NOTE_OWNER_TEXT, f'user texted to Ordubashy: """{cut(item.text)}"""'
        if item.channel in (NOTE, THREAD):
            text += f" ({'a note ' if item.channel == NOTE else ''}on {item.place})"
    elif item.kind == REPLY:
        lead = "Ordubashy answered the owner" if item.answers_owner else "Ordubashy wrote this while working on his own"
        if item.channel == THREAD:
            lead += f" on {item.place}"
        kind, text = NOTE_REPLY, f'{lead}: """{cut(item.text)}"""'
    else:
        subject = f": {item.about}" if item.about else ""
        kind, text = NOTE_SIGNOFF, f'Ordubashy raised a new signoff: "{item.text}"{subject} ({item.detail})'
    at = item.at.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return Note(item.key, kind, text, at)
