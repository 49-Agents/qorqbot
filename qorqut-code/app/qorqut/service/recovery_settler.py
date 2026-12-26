import logging
import threading

LOGGER = logging.getLogger(__name__)


class RecoverySettler:
    """Asks a writer that did not stop for a backup again, until its own proof ends the wait."""

    def __init__(self, quiescer, *, interval=5.0):
        self.quiescer, self.interval = quiescer, interval
        self._thread, self._stop = None, threading.Event()

    def start(self):
        if self._thread is None or not self._thread.is_alive():
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._work, args=(self._stop,), name="recovery-settler", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout=10):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                raise TimeoutError("The recovery settler is still finishing a step")

    def _work(self, stop):
        while not stop.wait(self.interval):
            try:
                self.quiescer.settle(cancelled=stop.is_set)
            except Exception as error:
                LOGGER.warning("Asking for a missing stop failed: %r", error)
