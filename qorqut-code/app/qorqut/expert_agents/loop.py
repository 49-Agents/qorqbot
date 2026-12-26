from threading import Event, Thread


class ServiceLoop:
    """One daemon thread that runs ``_loop`` until ``stop_event`` is set."""

    def __init__(self, name, interval):
        self._name = name
        self.interval = interval    # seconds
        self.stop_event, self.thread = Event(), None

    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self) -> None:
        if self.alive():
            return
        self.stop_event.clear()
        self.thread = Thread(target=self._loop, name=self._name, daemon=True)
        self.thread.start()

    def halt(self, timeout) -> bool:
        """Whether the thread is gone within ``timeout`` seconds."""
        self.stop_event.set()
        thread, self.thread = self.thread, None
        if thread is not None:
            thread.join(timeout)
        return thread is None or not thread.is_alive()
