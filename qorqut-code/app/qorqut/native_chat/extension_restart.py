"""A session keeps the skills it was prepared with, so a change of the extensions in effect restarts the open sessions it concerns."""

from __future__ import annotations

import logging
import threading
import uuid

from qorqut.managed_runtime import mode

from . import store
from .account_switch import restart_session
from .launch_options import session_open

LOG = logging.getLogger(__name__)
# Shown to the owner and logged: what happens to the agent's session.
SESSION = {
    "restarted": "Its session is being restarted now, so the change takes effect at once.",
    "not_open": "It has no session open, so it gets the change when its session next opens.",
    "terminal": "It runs in a terminal, so the owner has to close it and open it again for the change to take effect.",
    "unchanged": "What it has in effect did not change, so its session is left as it is.",
}
FAILED = "Its session could not be restarted; it gets the change when its session next opens."


def _in_background(work):
    threading.Thread(target=work, name="extension-restart", daemon=True).start()


class ExtensionRestarts:
    """Subscribes itself to ``extensions``. With ``held``, work waits for ``release``: Chat has to run before a session can open."""

    def __init__(self, chat, extensions, *, start=_in_background, held=False):
        self.chat, self.extensions, self._start = chat, extensions, start
        self._lock, self._held = threading.Lock(), [] if held else None
        extensions.subscribe(self.changed)

    def changed(self, changes):
        """Called on the committing thread."""
        affected: dict[str, dict] = {}  # agent id: its (extension, what) changes, as an ordered set
        for change in changes:
            for agent_id in change.affected:
                affected.setdefault(agent_id, {})[change.extension, change.what] = None
        if not affected:
            return

        def work():
            return self.restart({agent_id: list(found) for agent_id, found in affected.items()})
        with self._lock:
            if self._held is not None:
                self._held.append(work)
                return
        self._start(work)

    def release(self):
        with self._lock:
            waiting, self._held = self._held, None
        for work in waiting or ():
            self._start(work)

    def _open(self, agent_id) -> bool:
        return session_open(self.chat.managed, agent_id, unverified=False)

    def expected(self, agent_id, changed) -> str:
        """A key of ``SESSION``."""
        if not changed:
            return "unchanged"
        if mode.is_terminal(self.chat.runtime.paths):
            return "terminal"
        return "restarted" if self._open(agent_id) else "not_open"

    def restart(self, affected) -> dict:
        """The outcome for each agent: a key of ``SESSION``, or ``failed``."""
        outcomes = {}
        for agent_id, changes in affected.items():
            outcome = self.expected(agent_id, True)
            if outcome == "restarted":
                with self.chat.database.read() as uow:
                    profile = store.active_profile(uow.connection, agent_id, self.chat.runtime.paths)
                if profile is None:
                    outcome = "not_open"
                elif not restart_session(self.chat, profile, f"extensions:{uuid.uuid4().hex}", "an extension change"):
                    outcome = "failed"
            outcomes[agent_id] = outcome
            names = ",".join(dict.fromkeys(extension for extension, _ in changes))
            LOG.info("extension_change agent=%s extensions=%s %s", agent_id, names, SESSION.get(outcome, FAILED))
        return outcomes
