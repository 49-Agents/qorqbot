"""What the event streams have in common: how a thread wakes one, and the answers that several of them send."""
import asyncio
import threading


class Wake:
    """``set`` is for any thread, everything else for the loop of the stream. ``of``: what the stream is about, for whoever wakes it."""

    def __init__(self, loop: asyncio.AbstractEventLoop, of=None):
        self.of = of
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


class Shared:
    """The latest answer of each read that an open stream sends; it goes with the last stream that does. For the loop of the streams."""

    def __init__(self):
        self._held = {}

    def open(self, key):
        held = self._held.setdefault(key, _Held(key))
        held.users += 1
        return held

    def latest(self, key):
        """The answer as it is now, or None."""
        held = self._held.get(key)
        return held and held.answer

    def close(self, held):
        held.users -= 1
        if not held.users:
            self._held.pop(held.key, None)

    def __len__(self):
        return len(self._held)


class _Held:
    """``answer`` is read and replaced under ``lock``, so that whoever comes during a build waits for it and finds it."""

    def __init__(self, key):
        self.key, self.users, self.answer, self.lock = key, 0, None, asyncio.Lock()
