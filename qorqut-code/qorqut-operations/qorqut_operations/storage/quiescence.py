"""Generic writer barrier for full-installation recovery.

The caller must supply concrete writer controllers.  SQLite claims are only a last check: they do not identify
arbitrary processes which can still write a project checkout or persistent home.

This module owns the barrier's ordering and its refusal rules. The order is: refuse new mutations (waiting for
nothing), drain every writer controller so already admitted work finishes its receipts with the resources it owns,
and only then take the installation exclusive lock, wait for the admitted units to leave, close the database
maintenance gate and freeze the host and container writers. Closing the gate or taking the lock first would make
an admitted receipt unable to complete behind the maintenance state it was admitted before. Each controller
yields one verified ``QuiescenceProof``; a void ``stop`` is proof only by its documented stop/join contract and
any other result is none. The saved maintenance gate is closed only while every writer is proved stopped and is opened as
soon as the window ends, however it ends, so a window that fails cannot leave the installation closed for good. A drain or a
thaw that is not proved leaves admission of this process closed instead, which ends with the process: no copy was or is
being made, the stopped writers stay stopped, and ``settle`` asks again until the proof is there and brings everything back.
``settle`` also opens the saved gate that this window closed and could not open because the disk took no write, with the same
checks and only that one. An error of the window's own body is never replaced by one of leaving it, which is logged instead.
The writer inventory is complete or the barrier refuses: every required writer class has a concrete controller or a
``KnownZeroWriters`` whose emptiness is verified when the barrier runs, and a missing one is never read as zero.
Process inventory and its freeze/thaw implementation are a host controller passed in as ``host_writers``; a host
that also runs writers it can only pause (containers) passes their controller as the optional ``container_writers``.
Constructing a quiescer starts and stops nothing.

A window yields one ``RecoveryBarrierProof``, issued only after every drain and freeze succeeded, the maintenance and
admission boundary is closed, the claims are clear and the exclusive installation lock is held. The proof is not a
flag: it is the issuing quiescer's one current active generation, bound to the creating process and thread and to the
frozen source database's canonical path and file identity, and it is revoked before anything is thawed, resumed or
unlocked, on every exit. A recovery capture presents it (``verify_active``, ``require_database``) wherever it must prove
that the installation is still quiescent. It coordinates trusted code in this process; it is not isolation from code
running as the same operating-system user.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import logging
import os
import threading
from time import monotonic
from typing import Protocol

from qorqut_operations.contracts import ChangeSet, DomainError
from .admission import RecoveryAdmission
from .database import DatabaseIdentity, could_not_write
from .queue_indexes import HALF_DONE
from .receipts import stays_inside
from .recovery_gate import DatabaseMaintenanceGate

LOGGER = logging.getLogger(__name__)
# The writer classes every installation of the engine has; a composition declares more through ``required``.
CORE_WRITERS = ("background", "signoffs", "browser")


class UnprovenStop(TimeoutError):
    """A stop returned (or reported) without positive evidence that the worker stopped; it is a failed drain like a
    join timeout, never a stop."""


@dataclass(frozen=True)
class QuiescenceProof:
    """A controller's observed, bounded drain or freeze outcome."""
    controller: str
    state: str


@dataclass(frozen=True, eq=False)
class RecoveryBarrierProof:
    """The active proof that a ``RecoveryQuiescer`` window is established, yielded by ``quiesce`` and by nothing else.

    It has no switch a caller can set: it is active only while it is the issuing quiescer's current proof, in the
    process and thread that created it, with the database file it froze. ``controllers`` (the verified drain and freeze
    proofs) and ``source`` are read-only evidence, never authorization by themselves."""
    generation: int
    process_id: int
    thread_id: int
    source: DatabaseIdentity
    controllers: tuple
    issuer: object = field(repr=False)

    def verify_active(self):
        """Raise ``recovery_not_quiescent`` unless this exact proof is the issuing barrier's current window."""
        issuer = self.issuer
        if issuer._active is not self or issuer._generation != self.generation:
            raise DomainError("recovery_not_quiescent", "The recovery barrier proof is not the active window")
        if (os.getpid(), threading.get_ident()) != (self.process_id, self.thread_id):
            raise DomainError("recovery_not_quiescent", "The recovery barrier proof belongs to another process or thread")
        if not getattr(issuer.admission, "refusing", False):
            raise DomainError("recovery_not_quiescent", "Write admission is no longer closed for the recovery window")
        if self.source.replaced():
            raise DomainError("recovery_not_quiescent", "The frozen database file was replaced during the recovery window")

    def require_database(self, database):
        """Verify the window, then that ``database`` is the very file it froze (canonical path and file identity)."""
        self.verify_active()
        if DatabaseIdentity.of(getattr(database, "path", None)) != self.source:
            raise DomainError("recovery_not_quiescent", "The database is not the one this recovery barrier froze")


class DrainController(Protocol):
    """A writer that can be drained and later resumed (a service with ``stop``/``start`` via ``BoundedWriter``,
    or a host controller such as the browser leases)."""

    def drain(self, *, timeout) -> "QuiescenceProof": ...

    def resume(self) -> None: ...


class FreezeController(Protocol):
    """A host controller that freezes writers it can only pause (host terminals, containers) and thaws them.
    ``host_writers`` provides ``inventory_and_freeze``; the optional ``container_writers`` provides ``freeze``."""

    def thaw(self) -> None: ...


def void_stop(writer, timeout):
    """The documented contract of a void-return service: ``stop(timeout=...)`` joins its worker, raises
    ``TimeoutError`` if the worker survived and otherwise returns ``None``. Any other result is not stop evidence."""
    result = writer.stop(timeout=timeout)
    if result is not None:
        raise UnprovenStop(f"{type(writer).__name__}.stop returned {type(result).__name__}, not the void stop evidence")


def worker_alive(writer):
    thread = getattr(writer, "_thread", None)
    return bool(thread and thread.is_alive())


class BoundedWriter:
    """Adapt a known stop/join service to the recovery controller contract.

    ``stop`` is the service's explicit stop adapter: ``stop(writer, timeout)`` returns normally only once the worker
    has positively stopped and raises (``TimeoutError``, including ``UnprovenStop``) otherwise; the default is the
    void contract above. ``running`` says whether the service was running before the barrier, so only work that was
    actually running is restarted by ``start(writer)``, and only after the capture is complete and thawed."""

    def __init__(self, writer, name, *, stop=void_stop, running=worker_alive, start=lambda writer: writer.start()):
        self.writer, self.name, self._stop, self._running, self._start = writer, name, stop, running, start
        self._resume_required = None

    def drain(self, *, timeout):
        if self._resume_required is None:
            self._resume_required = bool(self._running(self.writer))
        self._stop(self.writer, timeout)
        return QuiescenceProof(self.name, "drained")

    def resume(self):
        if self._resume_required:
            self._start(self.writer)
        self._resume_required = None


class KnownZeroWriters:
    """Explicit inventory result for a writer class that has no writer in this composition.

    ``verify`` is evaluated every time the barrier drains, so the claim is checked against the composition's actual
    state when it matters and a writer that has since appeared is a refusal rather than an unexamined zero."""

    def __init__(self, name, verify=None):
        self.name, self.verify = name, verify

    def drain(self, *, timeout):
        if self.verify is not None and self.verify() is not True:
            raise DomainError("recovery_not_quiescent", f"The {self.name} writer inventory is no longer empty")
        return QuiescenceProof(self.name, "drained")

    def resume(self):
        return None


@dataclass
class _Waiting:
    """``missing`` are ``(name, ask)`` pairs, ``ask(timeout)`` returning only with the proof; ``resume`` the writers that are
    started again, in this order, once nothing is missing. ``closure`` is the saved gate if it is still closed, then also its
    ``gate`` and the database file (``source``) it was closed for."""
    missing: list
    resume: list
    gate: object = None
    closure: object = None
    source: object = None


@dataclass
class RecoveryQuiescer:
    """Yield only after concrete writers have stopped or frozen for recovery.

    The browser controller must drain its single-writer leases before returning from ``drain``.
    ``host_writers`` is mandatory whenever inventory finds legacy host writers: this barrier never treats resource
    claims or PID labels as proof that such terminals are harmless. ``writers`` holds the composition's further
    named controllers (registered through ``register_writer``) and ``required`` the further writer classes whose
    controller must exist; a required class without one, or with an object that cannot drain and resume, refuses
    the barrier before anything is stopped.
    """
    database: object
    admission: RecoveryAdmission | None = None
    background: object | None = None
    signoffs: object | None = None
    # Optional writers of the engine's own inventory: they become required when the composition names them.
    telegram: object | None = None
    browser_writers: object | None = None
    container_writers: object | None = None  # optional: frozen with the host writers when the composition has any
    host_writers: object | None = None
    installation_lock: object | None = None
    maintenance_gate: object | None = None
    writers: dict = field(default_factory=dict)
    required: tuple = ()
    # One window at a time per quiescer: ``_barrier`` refuses a second attempt before it touches anything, ``_generation``
    # numbers the windows and ``_active`` is the issued proof of the current one (None outside a verified window).
    _barrier: object = field(default_factory=threading.Lock, init=False, repr=False)
    _generation: int = field(default=0, init=False, repr=False)
    _active: object = field(default=None, init=False, repr=False)
    # What an ended window still waits for (``settle``), and why this process refuses writes outside a window: ``waiting``
    # (something is not proved stopped), ``not_started`` (a service did not start again), ``replaced`` (another database file),
    # ``unwritable`` (the disk does not take the opening of the saved gate; it is tried again) or ``closed`` (the gate could not
    # be opened for another reason). None while it does not. ``paused_by`` names the writer, if it is one.
    _waiting: object = field(default=None, init=False, repr=False)
    _settling: object = field(default_factory=threading.Lock, init=False, repr=False)
    # The writers that did not start again, in the order they are started: every later end of a window tries them too.
    _unstarted: list = field(default_factory=list, init=False, repr=False)
    paused: str | None = field(default=None, init=False)
    paused_by: str | None = field(default=None, init=False)

    def register_writer(self, name, controller):
        """Add one named controller to the inventory; a name is registered once."""
        named = {"background", "signoffs", "telegram", "browser"}
        if not isinstance(name, str) or not name or name in named or name in self.writers:
            raise DomainError("invalid_configuration", f"Recovery writer {name!r} is invalid or already registered")
        self.writers[name] = controller
        return controller

    def inventory(self):
        """The ordered ``(name, controller)`` drains, or a refusal that names every missing or unusable class.

        The composition's registered writers drain first (in registration order, the host's own stop order); the
        engine's classes follow. Nothing is stopped by asking."""
        named = (("background", self.background), ("signoffs", self.signoffs), ("telegram", self.telegram),
                 ("browser", self.browser_writers))
        engine = {name: controller for name, controller in named if controller is not None}
        controllers = {**self.writers, **engine}
        required = dict.fromkeys((*CORE_WRITERS, *self.required))
        problems = [name for name in required if controllers.get(name) is None]
        problems += [name for name, controller in controllers.items()
                     if not (callable(getattr(controller, "drain", None)) and callable(getattr(controller, "resume", None)))]
        if problems:
            raise DomainError("recovery_not_quiescent", "Recovery writer inventory is incomplete: " + ", ".join(sorted(set(problems))))
        return tuple(controllers.items())

    def _claims_clear(self):
        with self.database.read() as uow:
            return not uow.connection.execute("SELECT 1 FROM resource_claims LIMIT 1").fetchone()

    def _half_done(self):
        """What the owner is told when a claim belongs to a change that only a start takes up; nothing for any other claim. A change
        with an effect outside this installation is not taken up by a start either."""
        with self.database.read() as uow:
            found = uow.connection.execute(HALF_DONE).fetchall()
        if not found:
            return None
        def taken_up(content, digest, category):
            try:
                plan = ChangeSet.from_bytes(content, expected_hash=digest)
            except DomainError:
                return False
            # Without a Signoff there is no category, and a start takes up every plan that can be read.
            return category is None or category == "internal_change" and stays_inside(plan)

        cleared = all(taken_up(*row) for row in found)
        return {"owner_message": "An earlier change is only half finished, so no backup can be made."
                                 + (" Restart Qorqbot to clear this." if cleared else "")}

    @staticmethod
    def _proof(value, expected):
        if not isinstance(value, QuiescenceProof) or value.state != expected:
            raise DomainError("recovery_not_quiescent", "Recovery controller returned no verified quiescence proof")
        return value

    def refuse_replaced(self, *, timeout=30):
        """Refuse a window when another file is in the place of the one this process serves since its start: a copy would hold
        that file, and what this process has changed since then is not in it. Changes are refused from here on, as after a
        replacement during a window, and the services are told to stop, at most ``timeout`` seconds in all. The saved gate is not
        touched, so what the served file holds can still be read. Open sessions go on; their changes are refused too."""
        served = getattr(self.database, "served", None)
        if self.paused == "replaced" or served is None or not served.replaced():
            return
        if not self._barrier.acquire(blocking=False):
            raise DomainError("recovery_not_quiescent", "Another recovery barrier is in progress", retryable=True)
        try:
            self.admission.refuse_new()
            self._pause("replaced")
            LOGGER.warning("The database file was replaced while Qorqbot was running; writes stay refused")
            deadline = monotonic() + timeout
            for name, writer in self.inventory():
                try:
                    writer.drain(timeout=max(1, int(deadline - monotonic())))
                except Exception as exc:  # noqa: BLE001 - changes are refused already, whatever it says
                    LOGGER.warning("%s did not stop after the database file was replaced: %r", name, exc)
        finally:
            self._barrier.release()
        raise DomainError("database_replaced", "The database file was replaced; writes stay refused")

    @contextmanager
    def quiesce(self, *, timeout=30):
        if self.installation_lock is None:
            raise DomainError("recovery_not_quiescent", "Recovery installation lock is not installed")
        if type(timeout) is not int or not 1 <= timeout <= 600:
            raise DomainError("validation_error", "Recovery quiescence timeout must be bounded")
        if self.admission is None:
            raise DomainError("recovery_not_quiescent", "Recovery mutation admission is not installed")
        if getattr(self.admission, "sealed", False):
            raise DomainError("recovery_not_quiescent", "Write admission is sealed for shutdown")
        if getattr(self.admission, "shutting_down", False):
            raise DomainError("recovery_not_quiescent", "Shutdown has begun; no recovery window can start")
        if self.paused in ("replaced", "closed"):
            raise DomainError("recovery_not_quiescent", "This process cannot open writes again; Qorqbot must be restarted first")
        # A full installation can contain legacy host terminals. The caller must provide a controller that
        # inventories them; no flag can claim that they do not exist.
        if self.host_writers is None:
            raise DomainError("recovery_not_quiescent", "Recovery legacy-writer inventory is not installed")
        controllers = self.inventory()
        gate = self.maintenance_gate or DatabaseMaintenanceGate(self.database)
        self.refuse_replaced(timeout=timeout)
        source = getattr(self.database, "served", None) or DatabaseIdentity.of(getattr(self.database, "path", None))
        deadline = monotonic() + timeout
        drained, frozen, evidence = [], [], []
        closure, asked, handed_over, ended = None, None, [], False

        def remaining():
            value = deadline - monotonic()
            if value <= 0:
                raise TimeoutError("recovery writer deadline elapsed")
            return max(1, int(value))

        # A second window in this process is refused at once and touches nothing: it could otherwise resume the services
        # or reopen admission beneath the window that is running, or beneath one that still waits for a proof.
        if not self._barrier.acquire(blocking=False):
            raise DomainError("recovery_not_quiescent", "Another recovery barrier is in progress", retryable=True)
        self._generation += 1
        generation = self._generation
        try:
            with ExitStack() as locks:
                try:
                    # New external work is refused first and nothing waits on it; admitted work keeps its admission and
                    # settles while the controllers drain, because neither the lock nor the gate exists yet.
                    self.admission.refuse_new()
                    for name, writer in controllers:
                        limit = remaining()
                        # A class without a writer has nothing to wait for: its refusal is an answer, not a missing proof.
                        asked = None if isinstance(writer, KnownZeroWriters) else (name, writer)
                        evidence.append(self._proof(writer.drain(timeout=limit), "drained"))
                        drained.append(writer)
                        asked = None
                    try:
                        locks.enter_context(self.installation_lock.exclusive(timeout=remaining()))
                    except TimeoutError as exc:
                        raise DomainError("recovery_not_quiescent", "Admitted work or another process still holds the installation lock",
                                          retryable=True) from exc
                    # The exclusive lock drained managed file writers. Closing SQLite admission also rejects
                    # independent SQL-only callers. Neither transaction remains open while a controller is stopped.
                    limit = remaining()
                    asked = ("write admission", None)
                    self.admission.close_and_wait(timeout=limit)
                    asked = None
                    try:
                        closure = gate.close()
                    except BaseException:       # it may be saved all the same, so leaving the window undoes it
                        closure = getattr(gate, "begun", None)
                        raise
                    evidence.append(self._proof(self.host_writers.inventory_and_freeze(timeout=remaining()), "frozen"))
                    frozen.append(self.host_writers)
                    if self.container_writers is not None:
                        evidence.append(self._proof(self.container_writers.freeze(timeout=remaining()), "frozen"))
                        frozen.append(self.container_writers)
                    if not self._claims_clear():
                        raise DomainError("recovery_not_quiescent", "Durable file effects remain in progress",
                                          details=self._half_done())
                    if source.replaced():
                        raise DomainError("recovery_not_quiescent", "The database file was replaced while the barrier was established")
                    gate.established(closure)
                    # Issued only here: every drain and freeze is proved, the boundary is closed, claims are clear and the
                    # exclusive lock is held.
                    proof = RecoveryBarrierProof(generation, os.getpid(), threading.get_ident(), source, tuple(evidence), self)
                    self._active = proof
                    yield proof
                    ended = True
                except TimeoutError as exc:
                    raise DomainError("recovery_not_quiescent", "A writer did not drain before recovery", retryable=True,
                                      details={"part": asked[0]} if asked else None) from exc
                finally:
                    # Revoked first, before anything is thawed, resumed or unlocked, on every exit.
                    self._active = None
                    problem = self._leave(gate, closure, source, drained, frozen, asked, handed_over)
                    if problem is not None:
                        if ended:
                            raise problem
                        LOGGER.warning("A recovery window that had failed could not be left cleanly: %r", problem)
        finally:
            if not handed_over:             # otherwise ``settle`` ends the attempt, and may already have done so
                self._barrier.release()

    def _leave(self, gate, closure, source, drained, frozen, asked, handed_over):
        """End a window, whatever it reached, and return what went wrong in that, or ``None``. ``asked`` names the drain that was
        never proved, if one was not."""
        missing, problem = [], None
        for writer in reversed(frozen):
            try:
                writer.thaw()
            except Exception as exc:  # noqa: BLE001 - whatever it is, the window still has to be left
                problem = problem or exc
                missing.append((type(writer).__name__, lambda _timeout, writer=writer: writer.thaw()))
        if asked is not None:
            name, writer = asked
            if writer is None:
                missing.append((name, lambda timeout: self.admission.close_and_wait(timeout=timeout)))
            else:
                missing.append((name, lambda timeout, writer=writer: self._proof(writer.drain(timeout=timeout), "drained")))
                drained.append(writer)      # it comes back with the others once it is proved stopped
        if closure is not None and source.replaced():
            # Another file is in the database's place. What it says about itself is not this window's to change, and this
            # process no longer serves the store it opened.
            self._pause("replaced")
            raise problem or DomainError("recovery_not_quiescent", "The database file was replaced; writes stay refused")
        # Workers may start their loops while admission is closed; none can claim work until every restart has succeeded.
        resume = [*(writer for writer in self._unstarted if writer not in drained), *reversed(drained)]
        unstarted = None if missing else self._resume(resume)
        unopened = None if closure is None else self._open_saved(gate, closure)
        if missing:
            self._pause("waiting", missing[0][0])
            LOGGER.warning("Writes stay refused until it is proved that this has stopped: %s", ", ".join(name for name, _ in missing))
        elif unstarted is None and unopened is not None:
            LOGGER.warning("The saved maintenance gate could not be opened; writes stay refused: %r", unopened)
            self._pause("unwritable" if could_not_write(unopened) else "closed")
        elif unstarted is None:
            self._reopen()
        if missing or self.paused == "unwritable":
            handed_over.append(True)
            self._waiting = _Waiting(missing, resume, *((gate, closure, source) if unopened is not None else ()))
        return problem or unstarted or unopened

    @staticmethod
    def _open_saved(gate, closure):
        """Open the saved gate this window closed, if it still is that one; the failure, or ``None``."""
        try:
            gate.restore(closure)
        except Exception as exc:  # noqa: BLE001 - whatever it is, writes stay refused, and the owner is told that they do
            return exc
        return None

    def _resume(self, writers, cancelled=lambda: False):
        """Start the stopped writers again, in this order; the first failure, or ``None``. Asked to stop, it ends early."""
        while writers and not cancelled():
            try:
                writers[0].resume()
            except Exception as exc:  # noqa: BLE001 - a start can fail in any way, and the saved gate must open all the same
                self._unstarted = list(writers)
                self._pause("not_started", getattr(writers[0], "name", type(writers[0]).__name__))
                LOGGER.warning("A service did not start again after a recovery window; writes stay refused: %r", exc)
                return exc
            writers.pop(0)
        if not writers:
            self._unstarted = []
        return None

    def _pause(self, reason, part=None):
        self.paused, self.paused_by = reason, part

    def _reopen(self):
        self._pause(None)
        self.admission.open()

    def settle(self, *, timeout=1, cancelled=lambda: False):
        """Ask once more for the proofs that an ended window is missing, and bring everything back when they are there. Then open
        the saved gate, if that could not be written before.

        Whoever runs this calls it again until it returns ``True``: nothing is waiting any more. ``cancelled`` is asked
        before every step, so a shutdown that has begun is never worked against: after it says yes no writer is started and
        admission is not opened. It never decides by time alone."""
        with self._settling:
            waiting = self._waiting
            if waiting is None:
                return True
            while waiting.missing:
                if cancelled():
                    return False
                name, ask = waiting.missing[0]
                try:
                    ask(timeout)
                except Exception as exc:  # noqa: BLE001 - whatever it is, it is no proof
                    LOGGER.debug("%s is still not proved stopped: %r", name, exc)
                    return False
                waiting.missing.pop(0)
                if waiting.missing:
                    self._pause("waiting", waiting.missing[0][0])
            problem = self._resume(waiting.resume, cancelled)
            if cancelled():
                return False
            if waiting.closure is not None:
                unopened = self._open_saved(waiting.gate, waiting.closure)
                if problem is None and could_not_write(unopened):
                    self._pause("unwritable")
                    return False
                if problem is None and unopened is not None:
                    problem = unopened
                    LOGGER.warning("The saved maintenance gate could not be opened; writes stay refused: %r", unopened)
                    self._pause("replaced" if waiting.source.replaced() else "closed")
            self._waiting = None
            if problem is None:
                self._reopen()
            self._barrier.release()
            return True
