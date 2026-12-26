from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from threading import Condition, local
from time import monotonic

from qorqut_operations.contracts import DomainError

from .database import mark_begun
from .locks import held_lock


class InstallationRecoveryLock:
    """Writers share the lock; a recovery holds it exclusively."""

    def __init__(self, path):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise DomainError("invalid_configuration", "The recovery lock needs an explicit absolute path")

    @contextmanager
    def acquire(self, *, exclusive, timeout):
        if type(timeout) is not int or not 0 <= timeout <= 600:
            raise ValueError("Recovery lock timeout must be bounded")
        with held_lock(self.path, TimeoutError("installation recovery lock is busy"), timeout=timeout, exclusive=exclusive):
            yield

    def shared(self, *, timeout=600):
        return self.acquire(exclusive=False, timeout=timeout)

    def exclusive(self, *, timeout):
        return self.acquire(exclusive=True, timeout=timeout)

    @contextmanager
    def writer(self):
        with ExitStack() as held:
            try:
                held.enter_context(self.shared(timeout=0))
            except TimeoutError:
                raise DomainError("maintenance", "Writes are unavailable during recovery", retryable=True) from None
            yield


class RecoveryAdmission:
    """Refuses new outer writer units before ``admit`` (``serving=False``), from ``refuse_new`` to ``open``, and after a shutdown
    began. What was admitted goes on, with the units nested in it on the same thread."""

    def __init__(self, *, installation_lock=None, serving=True):
        self.installation_lock = installation_lock
        self._condition, self._local = Condition(), local()
        self._serving, self._recovering, self._shutdown, self._sealed = bool(serving), False, False, False
        self._active = 0

    def _refusal(self):
        if self._shutdown:
            return "Writes are unavailable: shutdown has begun"
        if not self._serving:
            return "Writes are unavailable until the backend owns and has started the instance"
        return "Writes are unavailable during recovery" if self._recovering else None

    @contextmanager
    def writer(self):
        if getattr(self._local, "inside", False):
            yield
            return
        with self.installation_lock.writer() if self.installation_lock is not None else nullcontext():
            with self._condition:
                if refusal := self._refusal():
                    raise DomainError("maintenance", refusal, retryable=True)
                self._active += 1
            mark_begun()
            self._local.inside = True
            try:
                yield
            finally:
                self._local.inside = False
                with self._condition:
                    self._active -= 1
                    self._condition.notify_all()

    @property
    def refusing(self):
        return self._refusal() is not None

    @property
    def admitted(self):
        return self._active

    @property
    def serving(self):
        return self._serving

    @property
    def shutting_down(self):
        return self._shutdown

    @property
    def sealed(self):
        return self._sealed

    def refuse_new(self):
        with self._condition:
            self._recovering = True

    def withhold(self):
        with self._condition:
            self._serving = False

    def admit(self):
        with self._condition:
            if self._shutdown:
                raise DomainError("maintenance", "Write admission is closed for shutdown")
            self._serving = True

    def begin_shutdown(self):
        with self._condition:
            self._shutdown = True

    def close_and_wait(self, *, timeout):
        deadline = monotonic() + timeout
        with self._condition:
            self._recovering = True
            while self._active:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("admitted write did not drain")
                self._condition.wait(remaining)

    def seal(self, *, timeout):
        """For good, even when an admitted unit does not leave in time."""
        with self._condition:
            self._sealed = self._shutdown = True
        self.close_and_wait(timeout=timeout)

    def open(self):
        """Ends only the refusal of a recovery."""
        with self._condition:
            if self._sealed:
                raise DomainError("maintenance", "Write admission is sealed for shutdown")
            self._recovering = False
