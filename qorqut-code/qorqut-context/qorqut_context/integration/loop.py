from __future__ import annotations

import math
import threading
import time

_PROGRESS = ("published", "discarded", "input_blocked")
# These leave the same input where it was, so repeating the step at once would only repeat the failure.
_STALLED = ("discard_failed", "unrecorded")


class ContextDriverLoop:
    """Runs ``recover`` once per start and then ``step`` on one thread. Both return a mapping with a ``status``."""

    def __init__(self, recover, step, *, poll_seconds: float = 2.0, max_backoff_seconds: float = 60.0):
        if not 0 < poll_seconds <= max_backoff_seconds:
            raise ValueError("The driver loop needs a positive poll interval no larger than its backoff ceiling")
        self._recover, self._step, self.poll_seconds, self.max_backoff_seconds = recover, step, poll_seconds, max_backoff_seconds
        self._most_failures = max(1, math.ceil(math.log2(max_backoff_seconds / poll_seconds)))
        self._guard, self._stop, self._wake = threading.Lock(), threading.Event(), threading.Event()
        self._thread = self.recovered = self.last = self.last_error = None
        self.failures = 0

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> dict:
        with self._guard:
            if self.running:
                return {"status": "stopping"} if self._stop.is_set() else self.recovered or {"status": "running"}
            self._stop.clear()
            try:
                self.recovered = self._recover()
            except Exception as error:  # The steps repeat the work.
                self.recovered = {"status": "recover_failed", "error": f"{type(error).__name__}: {error}"}
            self._thread = threading.Thread(target=self._run, name="context-queue-driver", daemon=True)
            self._thread.start()
            return self.recovered

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 5.0) -> dict:
        """Wait up to ``timeout`` seconds. While a step is ``in_flight`` the database and the Context must stay usable."""
        with self._guard:
            thread = self._thread
            self._stop.set()
            self._wake.set()
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                return {"stopped": False, "in_flight": True}
        self._thread = None
        return {"stopped": True, "in_flight": False}

    def _run(self):
        while not self._stop.is_set():
            status = None
            try:
                self.last, self.last_error = self._step(), None
                status = self.last["status"]
            except Exception as error:
                self.last_error = f"{type(error).__name__}: {error}"
            stalled = status is None or status in _STALLED
            self.failures = min(self.failures + 1, self._most_failures) if stalled else 0
            if status not in _PROGRESS:
                self._wake.wait(min(self.poll_seconds * 2 ** self.failures, self.max_backoff_seconds))
                self._wake.clear()

    def diagnostics(self) -> dict:
        return {"running": self.running, "recovered": self.recovered, "last": self.last, "last_error": self.last_error,
                "consecutive_failures": self.failures, "poll_seconds": self.poll_seconds, "observed_at": time.time()}
