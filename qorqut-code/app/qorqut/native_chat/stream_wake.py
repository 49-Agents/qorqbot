from __future__ import annotations

import asyncio
import threading
import weakref

from qorqut.transport.shared import Shared, Wake

from . import store

_LOCK = threading.Lock()
_BY_FEED: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


class StreamWakes:
    """The open streams of one change feed."""

    def __init__(self):
        self._guard, self._open = threading.Lock(), set()
        self.pages = Shared()  # (owner, agent, entries) -> the page the streams send, and when its read began

    def _wake(self, concerns) -> None:
        with self._guard:
            found = [wake for wake in self._open if concerns(wake)]
        for wake in found:
            wake.set()

    def committed(self) -> None:
        """Runs on the committing thread, which knows the agents that its commit advanced."""
        agents = store.take_bumped()
        if agents:
            self._wake(lambda wake: wake.of in agents)

    def notify(self) -> None:
        """Another process wrote, and nothing says for which agent."""
        self._wake(lambda wake: True)

    def open(self, agent_id: str) -> Wake | None:
        """None outside an asyncio loop."""
        try:
            wake = Wake(asyncio.get_running_loop(), agent_id)
        except RuntimeError:
            return None
        with self._guard:
            self._open.add(wake)
        return wake

    def close(self, wake: Wake | None) -> None:
        with self._guard:
            self._open.discard(wake)

    def __len__(self) -> int:
        with self._guard:
            return len(self._open)


def wakes_for(changes) -> StreamWakes | None:
    """One per feed, which it listens to from the first use on."""
    if changes is None:
        return None
    with _LOCK:
        if changes not in _BY_FEED:
            wakes = _BY_FEED[changes] = StreamWakes()
            changes.add_commit_listener(wakes.committed)
            changes.add_wildcard_listener(wakes.notify)
        return _BY_FEED[changes]
