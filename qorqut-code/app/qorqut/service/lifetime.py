from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import logging
import threading

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.quiescence import QuiescenceProof, UnprovenStop

LOGGER = logging.getLogger(__name__)
ADMISSION_DRAIN_SECONDS = 5


@dataclass(frozen=True)
class ServiceStep:
    """``absent`` says why an optional service is None. ``recovery``: the recovery barrier drains a ``writer``, holds an ``engine``
    step's controller itself, and is entered by a ``caller``, which therefore stops before all others."""

    name: str
    service: object | None
    start: Callable[[], object] | None = None
    stop: Callable[[str, object, float], object] | None = None
    absent: str | None = None
    timeout: float = 5
    required: bool = False
    recovery: str = "writer"
    running: Callable[[object], bool] | None = None

    @property
    def installed(self):
        return self.service is not None

    @property
    def state(self):
        if not self.installed:
            return "absent: " + (self.absent or "not configured")
        return "disabled" if getattr(self.service, "enabled", True) is False else "installed"

    def drain(self, timeout=None):
        proof = self.stop(self.name, self.service, self.timeout if timeout is None else timeout)
        if isinstance(proof, QuiescenceProof) and (proof.controller, proof.state) == (self.name, "drained"):
            return proof
        raise UnprovenStop(f"{self.name}: the stop adapter returned no positive drain evidence")


@dataclass(frozen=True)
class ShutdownReport:
    """``failed`` is (name, evidence); ``held`` was left running beneath an unproven recovery caller."""

    stopped: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()
    admission_closed: bool = False
    database_closed: bool = False
    ownership_released: bool = False
    held: tuple[str, ...] = ()

    @property
    def clean(self):
        return not self.failed and self.admission_closed and self.database_closed and self.ownership_released


class ShutdownIncomplete(RuntimeError):
    def __init__(self, report: ShutdownReport):
        names = ", ".join(name for name, _ in report.failed) or "write admission"
        super().__init__(f"Shutdown is incomplete; the database remains open: {names}")
        self.report = report


@dataclass
class LifetimeState:
    """``phase``: new, running, failed_start, stopping or stopped. ``incomplete``: name -> evidence of a missing drain proof."""

    ownership: object | None = None
    running: set = field(default_factory=set)
    incomplete: dict = field(default_factory=dict)
    phase: str = "new"
    report: ShutdownReport | None = None
    mutex: threading.RLock = field(default_factory=threading.RLock, repr=False)


@dataclass
class ServiceLifetime:
    """``before`` runs on the owned instance ahead of ``validate``, ``prepare`` after it."""

    database: object
    admission: object | None
    validate: Callable[[], object]
    prepare: tuple[Callable[[], object], ...]
    steps: tuple[ServiceStep, ...]
    stop_order: tuple[str, ...]
    state: LifetimeState
    before: Callable[[], object] = lambda: None

    @property
    def running(self):
        return self.state.running

    def inventory(self):
        return tuple((step.name, step.state) for step in self.steps)

    def _take(self):
        state = self.state
        if state.phase in ("stopping", "stopped"):
            raise DomainError("lifetime_closed", "This runtime's lifetime has ended or is being shut down; assemble a new one")
        if state.incomplete:
            raise DomainError("lifetime_incomplete", f"A service whose drain is unproven remains "
                              f"({', '.join(sorted(state.incomplete))}); complete stop() before starting again")
        if state.ownership is None:
            raise DomainError("ownership_unavailable", "This runtime has no instance ownership to take")
        state.ownership.acquire()

    def _admission(self, change):
        if self.admission is not None:
            getattr(self.admission, change)()

    def _admit(self):
        try:
            self.validate()
            self._admission("admit")
        except BaseException:
            self._admission("withhold")
            raise

    def own(self):
        with self.state.mutex:
            self._take()
            self._admit()
            return self

    def start(self):
        state = self.state
        with state.mutex:
            if state.phase == "running":
                state.ownership.verify()
                return self
            self._take()
            started = []
            try:
                self.before()
                self._admit()
                for prepare in self.prepare:
                    prepare()
                for step in self.steps:
                    if step.installed and step.start is not None and step.name not in state.running:
                        started.append(step)  # first: a start that raises may have begun work
                        step.start()
            except BaseException as error:
                self._admission("withhold")
                self._unwind(started, error)
                state.phase = "failed_start"
                raise
            state.running.update(step.name for step in started)
            state.phase = "running"
            return self

    def release(self):
        with self.state.mutex:
            self._admission("withhold")
            if self.state.phase == "new" and self.state.ownership is not None:
                self.state.ownership.release()

    def _drain(self, steps, warning):
        """Recovery callers go first; one without proof may still own the other services, so those are held as they are."""
        stopped, failed, held, blocker = [], [], [], None
        for step in sorted(steps, key=lambda step: step.recovery != "caller"):
            if blocker and step.recovery != "caller":
                held.append(step.name)
            elif step.stop is not None:
                try:
                    step.drain()
                except Exception as error:
                    LOGGER.warning(warning, step.name, error)
                    self._unproven(failed, step.name, error)
                    if step.recovery == "caller":
                        blocker = blocker or step.name
                else:
                    stopped.append(step.name)
                    self.state.incomplete.pop(step.name, None)
        return stopped, failed, held, blocker

    def _unproven(self, failed, name, error):
        failed.append((name, repr(error)))
        self.state.incomplete[name] = repr(error)

    def _unwind(self, started, error):
        stopped, failed, held, blocker = self._drain(reversed(started), "Service %s did not unwind after a failed start: %s")
        self.state.incomplete.update(dict.fromkeys(held, f"held beneath the unproven {blocker}"))
        self.state.running.update(held)
        note = f"backend cleanup after the failed start: unwound {', '.join(stopped) or 'nothing'}; "
        if failed:
            note += f"unproven {'; '.join(map(': '.join, failed))}; "
        if held:
            note += f"held beneath an unproven recovery orchestrator {', '.join(held)}; "
        error.add_note(note + "SQLite stays open and instance ownership is held")

    def stop(self):
        state = self.state
        with state.mutex:
            if state.phase == "stopped" and state.report is not None:
                return state.report
            state.phase = "stopping"
            steps = {step.name: step for step in self.steps}
            order = [steps[name] for name in self.stop_order]
            if len(steps) != len(set(self.stop_order)):
                raise ValueError("The stop order must name every retained service exactly once")
            self._admission("begin_shutdown")
            stopped, failed, held, blocker = self._drain(
                [step for step in order if step.installed and step.stop is not None], "Service %s could not prove its drain: %r")
            sealed = not blocker
            if sealed and self.admission is not None:
                try:
                    self.admission.seal(timeout=ADMISSION_DRAIN_SECONDS)
                    state.incomplete.pop("write admission", None)
                except TimeoutError as error:
                    sealed = False
                    self._unproven(failed, "write admission", error)
            if not failed:
                self.database.close()
                state.running.clear()
                state.incomplete.clear()
                if state.ownership is not None:
                    state.ownership.release()
                state.phase = "stopped"
            report = ShutdownReport(tuple(stopped), tuple(failed), sealed, not failed, not failed, tuple(held))
            if failed:
                raise ShutdownIncomplete(report)
            state.report = report
            return report
