"""While a hold (stop, backup) is set new session work is refused, but what counted work starts itself is admitted."""

from __future__ import annotations

from contextlib import contextmanager
import threading

from qorqut_operations.contracts import DomainError

HELD = ("maintenance", "Writes are unavailable during maintenance")


class SessionWork:
    def __init__(self):
        self._changed = threading.Condition()
        self._holds: set[str] = set()
        self._alive: dict[object, str] = {}  # one token per piece of work: its kind
        self._kept: list[tuple] = []  # ``later`` work that came during a hold
        self._here = threading.local()

    @property
    def held(self) -> bool:
        with self._changed:
            return bool(self._holds)

    def hold(self, name: str) -> None:
        with self._changed:
            self._holds.add(name)

    def hold_if_idle(self, name: str, timeout: float) -> bool:
        """Set the hold only when no work runs. The backend's own pass is waited for, at most ``timeout`` seconds."""
        with self._changed:
            self._changed.wait_for(lambda: set(self._alive.values()) != {"chat-pass"}, timeout)
            if not self._alive:
                self._holds.add(name)
            return not self._alive

    def release(self, name: str) -> None:
        with self._changed:
            self._holds.discard(name)
            if self._holds:
                return
            kept, self._kept = self._kept, []
        for kind, work in kept:
            self.later(kind, work)

    def _admit(self, kind: str) -> object | None:
        with self._changed:
            if self._holds and not getattr(self._here, "depth", 0):
                return None
            token = object()
            self._alive[token] = kind
            return token

    def _end(self, token) -> None:
        with self._changed:
            self._alive.pop(token, None)
            self._changed.notify_all()

    @contextmanager
    def _inside(self, token=None):
        """This thread is counted work for the block, which ends ``token``."""
        self._here.depth = getattr(self._here, "depth", 0) + 1
        try:
            yield
        finally:
            self._here.depth -= 1
            self._end(token)

    @contextmanager
    def unless_held(self, kind: str):
        """Yields False, and counts nothing, when a hold refuses the work."""
        token = self._admit(kind)
        if token is None:
            yield False
            return
        with self._inside(token):
            yield True

    @contextmanager
    def counted(self, kind: str):
        with self.unless_held(kind) as admitted:
            if not admitted:
                raise DomainError(*HELD, retryable=True)
            yield

    def during(self, kind: str, call):
        with self.counted(kind):
            return call()

    def carry(self, function):
        """For the helper threads of counted work: a hold does not refuse them."""
        def carried(*args):
            with self._inside():
                return function(*args)
        return carried

    def spawner(self, kind: str):
        """``spawn(target, *args)`` on a thread of its own, counted from the call on."""
        def spawn(target, *args) -> None:
            token = self._admit(kind)
            if token is None:
                raise DomainError(*HELD, retryable=True)
            self._thread(kind, token, target, args)
        return spawn

    def _thread(self, kind, token, target, args) -> None:
        def run():
            with self._inside(token):
                target(*args)
        try:
            threading.Thread(target=run, name=kind, daemon=True).start()
        except BaseException:
            self._end(token)
            raise

    def later(self, kind: str, work) -> None:
        """Run ``work()`` on a counted thread now, or once the last hold is released."""
        with self._changed:
            token = self._admit(kind)
            if token is None:
                self._kept.append((kind, work))
                return
        self._thread(kind, token, work, ())

    def wait(self, timeout: float) -> None:
        with self._changed:
            if not self._changed.wait_for(lambda: not self._alive, timeout):
                raise TimeoutError("Session work is still running: " + ", ".join(sorted(set(self._alive.values()))))
