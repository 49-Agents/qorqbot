from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
import threading
import time

_LOGGER = logging.getLogger(__name__)
MAXIMUM_SECONDS = 3600


@dataclass(frozen=True)
class ObserverState:
    started: bool
    stopping: bool
    snapshot_running: bool
    pending: bool
    passes: int
    failures: int
    last_error: str | None


@dataclass(frozen=True)
class ObserverStop:
    """``stopped`` only when the worker thread has ended."""

    stopped: bool
    snapshot_running: bool
    pending: bool
    last_error: str | None


class HistoryObserver:
    """One thread that runs ``snapshot`` right after ``start``, after commit hints and every ``interval`` seconds, but
    not before ``min_gap`` seconds (default: ``interval``) have passed since the last pass ended; after a failed one, not
    before ``retry_delay`` (same default) either. Hints meanwhile add up to one pass. It can start again once a ``stop``
    has reported ``stopped``."""

    def __init__(self, snapshot: Callable[[], object], *, interval: float = 60.0, retry_delay: float | None = None,
                 min_gap: float | None = None, wake=None, pause: Callable[[float], object] | None = None,
                 clock: Callable[[], float] | None = None):
        if not callable(snapshot):
            raise TypeError("The observer needs a snapshot callable")
        if not 0 < interval <= MAXIMUM_SECONDS:
            raise ValueError("The periodic scan interval is positive and bounded")
        retry_delay = interval if retry_delay is None else retry_delay
        min_gap = interval if min_gap is None else min_gap
        for seconds, what in ((retry_delay, "retry delay"), (min_gap, "minimum gap between passes")):
            if not 0 <= seconds <= MAXIMUM_SECONDS:
                raise ValueError(f"The {what} is non-negative and bounded")
        self._snapshot, self._interval, self._gap = snapshot, interval, min_gap
        self._failure_gap = max(min_gap, retry_delay)
        self._wake, self._pause, self._clock = wake or threading.Event(), pause, clock or time.monotonic
        self._transition = threading.Lock()  # held by start and by stop, also while stop waits for the worker
        self._lock = threading.Lock()  # guards everything below, never for long
        self._stop = threading.Event()  # each worker has its own, so that none is ever cleared under an old worker
        self._thread = None  # until a stop has seen it end
        self._running = self._pending = False
        self._passes = self._failures = 0
        self._last_error = None

    def start(self) -> None:
        if not self._transition.acquire(blocking=False):
            raise RuntimeError("The history observer is starting or stopping")
        try:
            with self._lock:
                if self._thread:
                    raise RuntimeError("The history observer is already started or its previous stop is not confirmed; "
                                       "call stop until it reports stopped")
                self._stop = threading.Event()
                self._pending = True
                self._wake.set()
                thread = threading.Thread(target=self._work, args=(self._stop,), name="operations-history-observer",
                                          daemon=True)
                thread.start()
                self._thread = thread
        finally:
            self._transition.release()

    def notify_commit(self) -> None:
        with self._lock:
            if not self._stop.is_set():
                self._pending = True
                self._wake.set()

    def stop(self, timeout: float) -> ObserverStop:
        """Waits at most ``timeout`` seconds, for a running snapshot too; a pass that has not begun is dropped."""
        if timeout < 0:
            raise ValueError("The stop timeout is not negative")
        deadline = time.monotonic() + timeout
        if not self._transition.acquire(timeout=timeout):
            with self._lock:
                return self._stopped(False)
        try:
            with self._lock:
                self._stop.set()
                thread = self._thread
            self._wake.set()
            if thread:
                thread.join(max(0.0, deadline - time.monotonic()))
            with self._lock:
                if thread and not thread.is_alive():
                    self._thread = None
                return self._stopped(self._thread is None)
        finally:
            self._transition.release()

    def _stopped(self, stopped):
        return ObserverStop(stopped, self._running, self._pending, self._last_error)

    def state(self) -> ObserverState:
        with self._lock:
            started = self._thread is not None
            return ObserverState(started, started and self._stop.is_set(), self._running, self._pending, self._passes,
                                 self._failures, self._last_error)

    def _work(self, stop):
        not_before = None
        while not stop.is_set():
            self._wake.wait(self._interval)
            if not_before is not None and not stop.is_set():
                remaining = not_before - self._clock()
                if remaining > 0:
                    (self._pause or stop.wait)(remaining)
            with self._lock:
                if stop.is_set():
                    return
                # From here on a hint asks for one more pass.
                self._wake.clear()
                self._pending, self._running = False, True
            error, gap = None, self._gap
            try:
                self._snapshot()
            except Exception as failure:
                error, gap = str(getattr(failure, "code", type(failure).__name__)), self._failure_gap
                _LOGGER.warning("History snapshot pass failed: %s", error)
            finally:
                ended = self._clock()
                with self._lock:
                    self._running = False
                    self._passes += 1
                    self._failures += error is not None
                    self._last_error = error
            not_before = ended + gap
