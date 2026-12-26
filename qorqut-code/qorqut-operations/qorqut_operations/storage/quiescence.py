"""The writer barrier around a copy of the whole installation. A window is undone however it ends; what cannot be proven stopped, or
a stored gate that the disk does not let open, keeps this process refusing writes until ``settle`` succeeds."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import partial
import logging
import os
import threading
from time import monotonic

from qorqut_operations.contracts import ChangeSet, DomainError

from .admission import RecoveryAdmission
from .database import DatabaseIdentity, could_not_write
from .queue_indexes import HALF_DONE
from .receipts import stays_inside
from .recovery_gate import DatabaseMaintenanceGate

LOGGER = logging.getLogger(__name__)


def _refusal(message, **more):
    return DomainError("recovery_not_quiescent", message, **more)


class UnprovenStop(TimeoutError):
    """Counts as a drain that did not end in time."""


@dataclass(frozen=True)
class QuiescenceProof:
    controller: str
    state: str


@dataclass(frozen=True, eq=False)
class RecoveryBarrierProof:
    generation: int
    process_id: int
    thread_id: int
    source: DatabaseIdentity
    controllers: tuple
    issuer: object = field(repr=False)

    def verify_active(self):
        if self.issuer._active is not self or self.issuer._generation != self.generation:
            raise _refusal("The recovery barrier proof is not the active window")
        if (self.process_id, self.thread_id) != (os.getpid(), threading.get_ident()):
            raise _refusal("The recovery barrier proof belongs to another process or thread")
        if not getattr(self.issuer.admission, "refusing", False):
            raise _refusal("Write admission is no longer closed for the recovery window")
        if self.source.replaced():
            raise _refusal("The frozen database file was replaced during the recovery window")

    def require_database(self, database):
        self.verify_active()
        if DatabaseIdentity.of(getattr(database, "path", None)) != self.source:
            raise _refusal("The database is not the one this recovery barrier froze")


def void_stop(writer, timeout):
    """For a service whose ``stop`` raises TimeoutError when its worker survives and returns None otherwise."""
    result = writer.stop(timeout=timeout)
    if result is not None:
        raise UnprovenStop(f"{type(writer).__name__}.stop returned {type(result).__name__}, not the void stop evidence")


def worker_alive(writer):
    thread = getattr(writer, "_thread", None)
    return bool(thread and thread.is_alive())


class BoundedWriter:
    """``stop(writer, timeout)`` returns only once the worker has stopped. Only a service that ran is started again."""

    def __init__(self, writer, name, *, stop=void_stop, running=worker_alive, start=lambda writer: writer.start()):
        self.writer, self.name = writer, name
        self._stop, self._running, self._start = stop, running, start
        self._was_running = None

    def drain(self, *, timeout):
        if self._was_running is None:
            self._was_running = bool(self._running(self.writer))
        self._stop(self.writer, timeout)
        return QuiescenceProof(self.name, "drained")

    def resume(self):
        if self._was_running:
            self._start(self.writer)
        self._was_running = None


class KnownZeroWriters:
    """A writer class that this composition does not have; ``verify()`` must still return True at every drain."""

    def __init__(self, name, verify=None):
        self.name, self.verify = name, verify

    def drain(self, *, timeout):
        if self.verify is not None and self.verify() is not True:
            raise _refusal(f"The {self.name} writer inventory is no longer empty")
        return QuiescenceProof(self.name, "drained")

    def resume(self):
        return None


@dataclass(eq=False)
class _Window:
    gate: object
    source: DatabaseIdentity
    closure: object = None
    # The drain not proven yet: (name, ask, writer); ``ask(timeout)`` returns only with the proof.
    asked: tuple | None = None
    drained: list = field(default_factory=list)
    frozen: list = field(default_factory=list)
    # What ``settle`` still has to do: (name, ask) pairs to prove, then writers to start.
    missing: list = field(default_factory=list)
    resume: list = field(default_factory=list)
    handed_over: bool = False


@dataclass
class RecoveryQuiescer:
    """Controllers have ``drain(timeout=)``, which returns a ``drained`` QuiescenceProof, and ``resume()``. ``host_writers`` has
    ``inventory_and_freeze(timeout=)`` and ``container_writers`` ``freeze(timeout=)``, both with ``thaw()`` and a ``frozen`` proof."""

    database: object
    admission: RecoveryAdmission | None = None
    background: object | None = None
    signoffs: object | None = None
    telegram: object | None = None
    browser_writers: object | None = None
    container_writers: object | None = None
    host_writers: object | None = None
    installation_lock: object | None = None
    maintenance_gate: object | None = None
    # More controllers by name, and more names that must have one.
    writers: dict = field(default_factory=dict)
    required: tuple = ()
    _barrier: object = field(default_factory=threading.Lock, init=False, repr=False)
    _generation: int = field(default=0, init=False, repr=False)
    _active: object = field(default=None, init=False, repr=False)
    _waiting: object = field(default=None, init=False, repr=False)
    _settling: object = field(default_factory=threading.Lock, init=False, repr=False)
    _unstarted: list = field(default_factory=list, init=False, repr=False)
    # Why this process refuses writes outside a window: waiting (for ``paused_by`` to stop), not_started (``paused_by`` did not start
    # again), replaced (the database file), unwritable (the disk does not take the opening of the gate) or closed (it failed).
    paused: str | None = field(default=None, init=False)
    paused_by: str | None = field(default=None, init=False)

    def _engine_writers(self):
        return {"background": self.background, "signoffs": self.signoffs, "telegram": self.telegram, "browser": self.browser_writers}

    def register_writer(self, name, controller):
        if not isinstance(name, str) or not name or name in self._engine_writers() or name in self.writers:
            raise DomainError("invalid_configuration", f"Recovery writer {name!r} is invalid or already registered")
        self.writers[name] = controller
        return controller

    def inventory(self):
        """In the order of the drains: the composition's own writers, then the engine's."""
        controllers = {**self.writers, **{name: writer for name, writer in self._engine_writers().items() if writer is not None}}
        unusable = {name for name in ("background", "signoffs", "browser", *self.required, *controllers)
                    if not all(callable(getattr(controllers.get(name), method, None)) for method in ("drain", "resume"))}
        if unusable:
            raise _refusal("Recovery writer inventory is incomplete: " + ", ".join(sorted(unusable)))
        return tuple(controllers.items())

    def _require_clear_claims(self):
        with self.database.read() as uow:
            if not uow.connection.execute("SELECT 1 FROM resource_claims LIMIT 1").fetchone():
                return
            half_done = uow.connection.execute(HALF_DONE).fetchall()

        def finished_by_a_start(content, digest, category):
            try:
                plan = ChangeSet.from_bytes(content, expected_hash=digest)
            except DomainError:
                return False
            return category is None or category == "internal_change" and stays_inside(plan)

        details = None
        if half_done:
            message = "An earlier change is only half finished, so no backup can be made."
            if all(finished_by_a_start(*row) for row in half_done):
                message += " Restart Qorqbot to clear this."
            details = {"owner_message": message}
        raise _refusal("Durable file effects remain in progress", details=details)

    @staticmethod
    def _proven(proof, state):
        if not isinstance(proof, QuiescenceProof) or proof.state != state:
            raise _refusal("Recovery controller returned no verified quiescence proof")
        return proof

    def _drain(self, writer, timeout):
        return self._proven(writer.drain(timeout=timeout), "drained")

    def _enter_barrier(self):
        if not self._barrier.acquire(blocking=False):
            raise _refusal("Another recovery barrier is in progress", retryable=True)

    def refuse_replaced(self, *, timeout=30):
        """Raises, with writes refused for good and the services stopped, when another file took the place of the served one."""
        served = getattr(self.database, "served", None)
        if self.paused == "replaced" or served is None or not served.replaced():
            return
        self._enter_barrier()
        try:
            self.admission.refuse_new()
            self._pause("replaced")
            LOGGER.warning("The database file was replaced while Qorqbot was running; writes stay refused")
            deadline = monotonic() + timeout
            for name, writer in self.inventory():
                try:
                    writer.drain(timeout=max(1, int(deadline - monotonic())))
                except Exception as exc:
                    LOGGER.warning("%s did not stop after the database file was replaced: %r", name, exc)
        finally:
            self._barrier.release()
        raise DomainError("database_replaced", "The database file was replaced; writes stay refused")

    def _check_ready(self, timeout):
        if self.installation_lock is None:
            raise _refusal("Recovery installation lock is not installed")
        if type(timeout) is not int or not 0 < timeout <= 600:
            raise DomainError("validation_error", "Recovery quiescence timeout must be bounded")
        if self.admission is None:
            raise _refusal("Recovery mutation admission is not installed")
        if getattr(self.admission, "sealed", False):
            raise _refusal("Write admission is sealed for shutdown")
        if getattr(self.admission, "shutting_down", False):
            raise _refusal("Shutdown has begun; no recovery window can start")
        if self.paused in ("replaced", "closed"):
            raise _refusal("This process cannot open writes again; Qorqbot must be restarted first")
        if self.host_writers is None:
            raise _refusal("Recovery legacy-writer inventory is not installed")

    @contextmanager
    def quiesce(self, *, timeout=30):
        self._check_ready(timeout)
        controllers = self.inventory()
        gate = self.maintenance_gate or DatabaseMaintenanceGate(self.database)
        self.refuse_replaced(timeout=timeout)
        source = getattr(self.database, "served", None) or DatabaseIdentity.of(getattr(self.database, "path", None))
        window, deadline, ended = _Window(gate, source), monotonic() + timeout, False
        self._enter_barrier()
        self._generation += 1
        generation = self._generation
        try:
            with ExitStack() as locks:
                try:
                    evidence = self._establish(window, controllers, locks, deadline)
                    self._active = proof = RecoveryBarrierProof(
                        generation, os.getpid(), threading.get_ident(), source, evidence, self)
                    yield proof
                    ended = True
                except TimeoutError as exc:
                    raise _refusal("A writer did not drain before recovery", retryable=True,
                                   details={"part": window.asked[0]} if window.asked else None) from exc
                finally:
                    self._active = None  # before anything is thawed, started or unlocked
                    problem = self._leave(window)
                    if problem is not None:
                        if ended:
                            raise problem
                        LOGGER.warning("A recovery window that had failed could not be left cleanly: %r", problem)
        finally:
            if not window.handed_over:  # else ``settle`` releases it, and may already have
                self._barrier.release()

    def _establish(self, window, controllers, locks, deadline):
        """Admitted work must still finish its receipts, so the lock and the gate follow only after every drain."""
        def remaining():
            left = deadline - monotonic()
            if left <= 0:
                raise TimeoutError("recovery writer deadline elapsed")
            return max(1, int(left))

        def prove(name, ask, writer=None):
            limit = remaining()
            # The refusal of a class without writers is an answer, not a missing proof.
            window.asked = None if isinstance(writer, KnownZeroWriters) else (name, ask, writer)
            proof = ask(limit)
            window.asked = None
            return proof

        evidence = []
        self.admission.refuse_new()
        for name, writer in controllers:
            evidence.append(prove(name, partial(self._drain, writer), writer))
            window.drained.append(writer)
        try:
            locks.enter_context(self.installation_lock.exclusive(timeout=remaining()))
        except TimeoutError as exc:
            raise _refusal("Admitted work or another process still holds the installation lock", retryable=True) from exc
        prove("write admission", lambda limit: self.admission.close_and_wait(timeout=limit))
        try:
            window.closure = window.gate.close()
        except BaseException:  # it may have been saved all the same
            window.closure = getattr(window.gate, "begun", None)
            raise
        for writer, method in ((self.host_writers, "inventory_and_freeze"), (self.container_writers, "freeze")):
            if writer is not None:
                evidence.append(self._proven(getattr(writer, method)(timeout=remaining()), "frozen"))
                window.frozen.append(writer)
        self._require_clear_claims()
        if window.source.replaced():
            raise _refusal("The database file was replaced while the barrier was established")
        window.gate.established(window.closure)
        return tuple(evidence)

    def _leave(self, window):
        """The first thing that went wrong in undoing the window, or None."""
        problem, missing = None, window.missing
        for writer in reversed(window.frozen):
            try:
                writer.thaw()
            except Exception as exc:
                problem = problem or exc
                missing.append((type(writer).__name__, lambda _, writer=writer: writer.thaw()))
        if window.asked:
            name, ask, writer = window.asked
            missing.append((name, ask))
            if writer is not None:
                window.drained.append(writer)
        if window.closure is not None and window.source.replaced():
            self._pause("replaced")  # the state of the other file is not this window's to change
            raise problem or _refusal("The database file was replaced; writes stay refused")
        window.resume = [*(writer for writer in self._unstarted if writer not in window.drained), *reversed(window.drained)]
        # Workers may start while admission is still closed: they can claim nothing until all of them have started.
        unstarted = None if missing else self._resume(window.resume)
        unopened = self._open_gate(window)
        if missing:
            self._pause("waiting", missing[0][0])
            LOGGER.warning("Writes stay refused until it is proved that this has stopped: %s", ", ".join(name for name, _ in missing))
        elif unstarted is None:
            if unopened is None:
                self._reopen()
            else:
                self._gate_stays_closed(unopened, "unwritable" if could_not_write(unopened) else "closed")
        if missing or self.paused == "unwritable":
            window.handed_over = True
            self._waiting = window
        return problem or unstarted or unopened

    @staticmethod
    def _open_gate(window):
        if window.closure is not None:
            try:
                window.gate.restore(window.closure)
            except Exception as exc:
                return exc
            window.closure = None
        return None

    def _gate_stays_closed(self, error, reason):
        LOGGER.warning("The saved maintenance gate could not be opened; writes stay refused: %r", error)
        self._pause(reason)

    def _resume(self, writers, cancelled=lambda: False):
        """The first failure, or None; writers that started are taken off the list."""
        while writers and not cancelled():
            try:
                writers[0].resume()
            except Exception as exc:
                self._unstarted = list(writers)
                self._pause("not_started", getattr(writers[0], "name", type(writers[0]).__name__))
                LOGGER.warning("A service did not start again after a recovery window; writes stay refused: %r", exc)
                return exc
            del writers[0]
        if not writers:
            self._unstarted = []
        return None

    def _pause(self, reason, part=None):
        self.paused, self.paused_by = reason, part

    def _reopen(self):
        self._pause(None)
        self.admission.open()

    def settle(self, *, timeout=1, cancelled=lambda: False):
        """Asks again for what an ended window is missing and then brings everything back; call it until it returns True.
        Once ``cancelled()`` holds, no writer is started and admission stays closed."""
        with self._settling:
            window = self._waiting
            if window is None:
                return True
            while window.missing:
                if cancelled():
                    return False
                name, ask = window.missing[0]
                try:
                    ask(timeout)
                except Exception as exc:
                    LOGGER.debug("%s is still not proved stopped: %r", name, exc)
                    return False
                del window.missing[0]
                if window.missing:
                    self._pause("waiting", window.missing[0][0])
            problem = self._resume(window.resume, cancelled)
            if cancelled():
                return False
            unopened = self._open_gate(window)
            if problem is None and unopened is not None:
                if could_not_write(unopened):
                    self._pause("unwritable")
                    return False
                self._gate_stays_closed(unopened, "replaced" if window.source.replaced() else "closed")
            self._waiting = None
            if problem is None and unopened is None:
                self._reopen()
            self._barrier.release()
            return True
