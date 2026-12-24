"""Asks a writer that did not stop for a backup again, until it has, and then lets everything come back.

A backup window that cannot prove a writer stopped ends without a copy: writes of this process stay refused and the stopped
services stay stopped (``RecoveryQuiescer``). This small service calls ``settle`` every few seconds. It decides nothing itself
and never by time: only the writer's own proof ends the wait.

It is a recovery orchestrator of the lifetime, like the nightly capture: a stop of Qorqbot asks it first and waits for it
before any other service is touched. It looks at its stop signal before every step, so it brings nothing back once a stop has
begun, and a step it was in the middle of is finished before the stop goes on."""

from __future__ import annotations

import logging
import threading

LOGGER = logging.getLogger(__name__)


class RecoverySettler:
    def __init__(self, quiescer, *, interval=5.0):
        self.quiescer, self.interval = quiescer, interval
        self._thread, self._stop = None, threading.Event()

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._work, args=(self._stop,), name="recovery-settler", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout=10):
        """Ask the thread to end and wait for it; ``TimeoutError`` while it is still in a step."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError("The recovery settler is still finishing a step")

    def _work(self, stop):
        while not stop.wait(self.interval):
            try:
                self.quiescer.settle(cancelled=stop.is_set)
            except Exception as error:  # noqa: BLE001 - the next round asks again
                LOGGER.warning("Asking for a missing stop failed: %r", error)
