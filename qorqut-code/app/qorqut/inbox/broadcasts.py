from datetime import datetime, timezone
import logging
from threading import Event, Thread

from qorqut_operations.contracts import DomainError
from qorqut_operations.inbox import BroadcastDispatch, Broadcasts as OperationsBroadcasts

from qorqut.agents.contact import owner_directed_target
from qorqut.agents.global_scope import active_global, global_profile_data, reaches_project

LOG = logging.getLogger(__name__)


def _schedule_state(uow, broadcast_id):
    row = uow.connection.execute("SELECT status FROM schedules WHERE id=? AND action_kind='message'",
                                 (broadcast_id,)).fetchone()
    return None if row is None else row["status"]


class Broadcasts(OperationsBroadcasts):
    def __init__(self, inbox, *, clock=lambda: datetime.now(timezone.utc)):
        super().__init__(inbox, active_global=active_global, global_profile_data=global_profile_data,
                         reaches_project=reaches_project, owner_directed_target=owner_directed_target, clock=clock)


class BroadcastDispatcher:
    def __init__(self, runtime, broadcasts, launch=None, *, clock=lambda: datetime.now(timezone.utc), interval=2):
        self.runtime, self.broadcasts, self.launch = runtime, broadcasts, launch
        self.clock, self.interval = clock, interval
        self.stop_event, self.thread = Event(), None

    @property
    def engine(self):
        """Built on each access, so a replaced runtime, launch port or clock takes effect."""
        return BroadcastDispatch(self.runtime.application, self.runtime.database, self.broadcasts,
                                 require_authority=self.runtime.require_authority, stopping=self.stop_event.is_set,
                                 schedule_state=_schedule_state, clock=lambda: self.clock())

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = Thread(target=self._loop, name="qorqut-broadcast-dispatch", daemon=True)
        self.thread.start()

    def stop(self, timeout=5):
        self.stop_event.set()
        if self.thread is None:
            return
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise TimeoutError("Broadcast dispatcher is still draining")
        self.thread = None

    def tick(self):
        return self.engine.tick()

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
            except DomainError as error:
                if error.code != "maintenance":
                    LOG.warning("Broadcast dispatcher paused this check: %s", error.code)
            except Exception:
                LOG.exception("Broadcast dispatcher could not finish a check")
            self.stop_event.wait(self.interval)
