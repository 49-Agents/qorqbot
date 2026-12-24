"""What opens, closes or replaces an agent's session right now, so that stopping Chat can wait for it.

Such work runs on many threads: a run's start, a wake, a compaction, a restart, the owner's own request. Each is counted here
from before its thread starts until it ends. A thread that stop does not know of would go on after the database is closed and
the instance is given back: it would close a session, open another and send a message for a service that has ended.

A *hold* (``stop``, ``backup``) ends the admission of new work. While any hold is set, new work is refused with the retryable
``maintenance`` refusal every closed write gives. Work that a counted thread starts itself is never refused, so what is in
flight can finish. Work that must not be lost (``later``) is kept, and runs when the last hold is released.
"""

from __future__ import annotations

from contextlib import contextmanager
import threading
import time

from qorqut_operations.contracts import DomainError

HELD = ("maintenance", "Writes are unavailable during maintenance")


class SessionWork:
    def __init__(self):
        self._changed = threading.Condition()
        self._holds: set[str] = set()
        self._alive: dict[object, str] = {}              # one entry per counted piece of work: what kind it is
        self._kept: list[tuple[str, object]] = []        # ``later`` work that came while a hold was set
        self._here = threading.local()

    # ----- holds ------------------------------------------------------------------------------------------------------

    @property
    def held(self) -> bool:
        with self._changed:
            return bool(self._holds)

    def hold(self, name: str) -> None:
        with self._changed:
            self._holds.add(name)

    def hold_if_idle(self, name: str, timeout: float) -> bool:
        """Set a hold only when nothing is being opened, closed or replaced; False, with no hold, when something is. The
        backend's pass (``chat-pass``) is counted too but is no such work by itself: it is waited for, at most ``timeout``, and
        what it has started by then counts. The look and the hold are one step, so nothing slips in between."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while all(kind == "chat-pass" for kind in self._alive.values()):
                if not self._alive:
                    self._holds.add(name)
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._changed.wait(remaining)
            return False

    def release(self, name: str) -> None:
        """End one hold. The last one to end starts the work that was kept."""
        with self._changed:
            self._holds.discard(name)
            kept = []
            if not self._holds:
                kept, self._kept = self._kept, []
        for kind, work in kept:
            self.later(kind, work)

    # ----- counted work -----------------------------------------------------------------------------------------------

    def _admit(self, kind: str) -> object | None:
        """Count one piece of work, or None when a hold is set and this thread is not itself counted work."""
        with self._changed:
            if self._holds and not getattr(self._here, "depth", 0):
                return None
            token = object()
            self._alive[token] = kind
            return token

    def _ended(self, token: object) -> None:
        with self._changed:
            del self._alive[token]
            self._changed.notify_all()

    @contextmanager
    def _inside(self):
        self._here.depth = getattr(self._here, "depth", 0) + 1
        try:
            yield
        finally:
            self._here.depth -= 1

    @contextmanager
    def unless_held(self, kind: str):
        """Work on the calling thread, counted until it ends. Yields False, and counts nothing, when a hold refuses it."""
        token = self._admit(kind)
        if token is None:
            yield False
            return
        try:
            with self._inside():
                yield True
        finally:
            self._ended(token)

    @contextmanager
    def counted(self, kind: str):
        """``unless_held`` for work that is refused with ``maintenance`` instead of being left out."""
        with self.unless_held(kind) as admitted:
            if not admitted:
                raise DomainError(*HELD, retryable=True)
            yield

    def during(self, kind: str, call):
        with self.counted(kind):
            return call()

    def carry(self, function):
        """``function`` for the helper threads of counted work (a pool): a hold set meanwhile does not refuse what they do. The
        work that waits for them is what is counted."""
        def carried(*args):
            with self._inside():
                return function(*args)
        return carried

    # ----- threads ----------------------------------------------------------------------------------------------------

    def spawner(self, kind: str):
        """``spawn(target, *args)``: run it on a thread of its own named ``kind``, counted from now until it ends."""
        def spawn(target, *args) -> None:
            token = self._admit(kind)
            if token is None:
                raise DomainError(*HELD, retryable=True)
            self._thread(kind, token, target, args)
        return spawn

    def _thread(self, kind, token, target, args) -> None:
        def run():
            try:
                with self._inside():
                    target(*args)
            finally:
                self._ended(token)
        try:
            threading.Thread(target=run, name=kind, daemon=True).start()
        except BaseException:
            self._ended(token)
            raise

    def later(self, kind: str, work) -> None:
        """``work()`` on a counted thread: now, or when the last hold is released."""
        with self._changed:
            token = self._admit(kind)                    # the condition's lock is reentrant
            if token is None:
                self._kept.append((kind, work))
                return
        self._thread(kind, token, work, ())

    # ----- the wait ---------------------------------------------------------------------------------------------------

    def wait(self, timeout: float) -> None:
        """Return as soon as no counted work is left; ``TimeoutError``, naming the kinds still alive, after ``timeout``. Set a
        hold first, or new work can keep it waiting."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while self._alive:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Session work is still running: " + ", ".join(sorted(set(self._alive.values()))))
                self._changed.wait(remaining)


__all__ = ["HELD", "SessionWork"]
