from __future__ import annotations

import asyncio
import threading
import weakref

from . import store

_LOCK = threading.Lock()
_BY_FEED: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


class Wake:
    """``set`` is for any thread, everything else for the loop of the stream."""

    def __init__(self, loop: asyncio.AbstractEventLoop, agent_id: str):
        self.agent_id = agent_id
        self._loop, self._event = loop, asyncio.Event()
        self._guard, self._under_way = threading.Lock(), False  # one call to the loop is enough until the next ``clear``

    def set(self) -> None:
        with self._guard:
            already, self._under_way = self._under_way, True
        if not already:
            try:
                self._loop.call_soon_threadsafe(self._event.set)
            except RuntimeError:
                pass  # the loop is closed, and the stream with it

    def clear(self) -> None:
        """Before a read, so that a commit during it is read next."""
        with self._guard:
            self._under_way = False
        self._event.clear()

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> None:
        await self._event.wait()


class StreamWakes:
    """The open streams of one change feed."""

    def __init__(self):
        self._guard, self._open = threading.Lock(), set()

    def _wake(self, concerns) -> None:
        with self._guard:
            found = [wake for wake in self._open if concerns(wake)]
        for wake in found:
            wake.set()

    def committed(self) -> None:
        """Runs on the committing thread, which knows the agents that its commit advanced."""
        agents = store.take_bumped()
        if agents:
            self._wake(lambda wake: wake.agent_id in agents)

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
