"""The On-call conversation the pane shows: the owner's words, the agent's replies and the feed notes.

One conversation is held: the active session's, or the last finished one, which stays readable until the next Start. It is
kept in ``<folder>/entries.jsonl`` (one entry per line; a later line of a key replaces the earlier one) beside
``session.json``, both private, so it is still there after a service restart.

An entry is ``{key, sequence, speaker, note_kind, text, timestamp, partial}``: ``speaker`` is ``owner``, ``oncall`` or
``note``, ``note_kind`` the feed note's kind (None for the service's own notes), ``sequence`` grows with every new entry.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from qorqut.managed_runtime import state as layout
from qorqut_system import private_files

SESSION_FILE = "session.json"
ENTRIES_FILE = "entries.jsonl"
SCHEMA_VERSION = 1
PAGE = 30
PAGE_LIMIT = 100
FILE_LIMIT = 32 * 1024 * 1024
LOG = logging.getLogger(__name__)


class ConversationStore:
    def __init__(self, folder):
        self.folder = Path(folder)
        self._lock = threading.RLock()
        self._entries: dict = {}           # key -> entry, in sequence order
        self._session: dict | None = None
        self._sequence = 0
        self._version = 0
        self._loaded = False

    # -- the session --------------------------------------------------------------------------------------------------

    def session(self) -> dict | None:
        with self._lock:
            self._load()
            return dict(self._session) if self._session else None

    def begin(self, session_id, *, started_at, model, effort) -> None:
        """A new conversation: the one held before is gone."""
        with self._lock:
            self._loaded = True
            self._entries, self._sequence = {}, 0
            self._session = {"id": session_id, "started_at": started_at, "ended_at": None, "model": model, "effort": effort}
            self._version += 1
            self._write(ENTRIES_FILE, b"")
            self._write_session()

    def finish(self, ended_at) -> None:
        """The session is over: nothing in it is still being written."""
        with self._lock:
            self._load()
            for entry in list(self._entries.values()):
                if entry["partial"]:
                    self.update(entry["key"], partial=False)
            if self._session and not self._session.get("ended_at"):
                self._session["ended_at"] = ended_at
                self._version += 1
                self._write_session()

    # -- entries ------------------------------------------------------------------------------------------------------

    def add(self, key, speaker, text, *, timestamp, note_kind=None, partial=False) -> dict | None:
        """The new entry, or None when the key is already held."""
        with self._lock:
            self._load()
            if key in self._entries:
                return None
            self._sequence += 1
            entry = {"key": key, "sequence": self._sequence, "speaker": speaker, "note_kind": note_kind, "text": text,
                     "timestamp": timestamp, "partial": bool(partial)}
            self._entries[key] = entry
            self._version += 1
            self._append(entry)
            return dict(entry)

    def update(self, key, *, text=None, partial=None) -> None:
        with self._lock:
            self._load()
            entry = self._entries.get(key)
            if entry is None:
                return
            changed = {**entry, **({} if text is None else {"text": text}),
                       **({} if partial is None else {"partial": bool(partial)})}
            if changed != entry:
                self._entries[key] = changed
                self._version += 1
                self._append(changed)

    def get(self, key) -> dict | None:
        with self._lock:
            self._load()
            entry = self._entries.get(key)
            return dict(entry) if entry else None

    def page(self, before=None, limit=PAGE) -> tuple:
        """``(entries, older)``: the newest ``limit`` entries before the ``before`` sequence, oldest first, and what to ask
        ``before`` for the page preceding them (None when there is none)."""
        limit = max(1, min(int(limit), PAGE_LIMIT))
        with self._lock:
            self._load()
            found = [entry for entry in self._entries.values() if before is None or entry["sequence"] < before]
            shown = [dict(entry) for entry in found[-limit:]]
            return shown, (shown[0]["sequence"] if len(found) > len(shown) else None)

    def latest(self) -> int:
        with self._lock:
            self._load()
            return self._sequence

    def version(self) -> int:
        """Grows with every change of the conversation; the events stream watches it."""
        with self._lock:
            return self._version

    # -- files --------------------------------------------------------------------------------------------------------

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        record = layout.read_json(self.folder / SESSION_FILE)
        session = record.get("session") if record else None
        if not isinstance(session, dict) or not isinstance(session.get("id"), str):
            return
        self._session = session
        try:
            lines = layout.read_private(self.folder / ENTRIES_FILE, FILE_LIMIT).split(b"\n")
        except (OSError, ValueError):
            return
        for line in lines:
            try:
                entry = json.loads(line)
                key, sequence = str(entry["key"]), int(entry["sequence"])
            except (ValueError, KeyError, TypeError):
                continue                  # the empty end, or a line cut off by a crash
            self._entries[key] = entry
            self._sequence = max(self._sequence, sequence)

    def _write_session(self) -> None:
        self._write(SESSION_FILE, json.dumps({"schema_version": SCHEMA_VERSION, "session": self._session},
                                             separators=(",", ":")).encode("utf-8"))

    def _write(self, name, data) -> None:
        try:
            layout.private_directory(self.folder)
            layout.write_private(self.folder / name, data)
        except (OSError, ValueError) as error:
            LOG.warning("On-call's %s could not be written: %s", name, type(error).__name__)

    def _append(self, entry) -> None:
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        try:
            with private_files.open_private_file(self.folder, ENTRIES_FILE, append=True) as stream:
                stream.write(line)
        except (OSError, ValueError) as error:
            LOG.warning("On-call's conversation could not be written: %s", type(error).__name__)
