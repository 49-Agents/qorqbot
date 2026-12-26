from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import threading
import uuid

from qorqut_operations.application.plans import utc_clock
from qorqut_operations.contracts import DomainError

from .. import Context, Pipeline, RunnerConfig
from .action_digest import ActionDigests, admit_revision
from .driver import AUTOMATIC_RETRY_DELAYS, LATER_RETRY_DELAYS, ContextQueueDriver
from .filing import FilingOutcomes
from .filing.filing import FilingPorts
from .filing.programs import FILE, INSTRUCT
from .graph_edits import ExecutionFacts
from .graph_edits.graph_edit import GraphEditPorts, GraphEdits
from .loop import ContextDriverLoop
from .questions import QuestionOutbox, QuestionStore
from .queue import ContextQueueOperations
from .queue.queue import require
from .usage.collector import ContextUsageCollector

LOGGER = logging.getLogger(__name__)
# A host's ``should_wake`` tells the driver's own transactions by it: they must not wake the loop that made them.
DRIVER_OPERATION_PREFIX = "context_queue_driver"


def driver_principal_id(installation_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"qorqut-v1.2:{installation_id}:context-driver"))


@dataclass(frozen=True)
class ContextLocations:
    repository: Path
    runtime: Path
    questions: Path
    locks: Path
    operations_root: Path


@dataclass(frozen=True)
class ContextSettings:
    """``runner`` is anything with the library's ``run`` contract; without it the library's own adapter runs."""
    runner: object = None
    config: RunnerConfig | None = None
    clock: object = utc_clock
    poll_seconds: float = 2.0
    max_backoff_seconds: float = 60.0
    usage_page_size: int = 100
    usage_max_pages: int = 5
    retry_delays: tuple = AUTOMATIC_RETRY_DELAYS
    # The waits once such an input has stepped aside; the last one repeats.
    later_retry_delays: tuple = LATER_RETRY_DELAYS

    def resolve(self) -> tuple[object, RunnerConfig]:
        def check(valid, message):
            require(valid, message, "invalid_configuration")

        check(self.config is None or isinstance(self.config, RunnerConfig),
              "The Context configuration must be the library's RunnerConfig")
        check(self.runner is None or callable(getattr(self.runner, "run", None)),
              "The Context runner must provide the library's run contract")
        own = getattr(self.runner, "config", None)
        check(self.config is None or own is None or own == self.config, "The Context runner and its configuration must match")
        config = self.config or own or RunnerConfig()
        check(isinstance(config, RunnerConfig), "The Context runner configuration is not the library's RunnerConfig")
        return self.runner, config


@dataclass(frozen=True)
class ContextComposition:
    context: Context
    pipeline: Pipeline
    outcomes: FilingOutcomes
    executions: ExecutionFacts
    queue: ContextQueueOperations
    filing: FilingPorts
    graph_edits: GraphEdits
    settings: ContextSettings
    on_revision: object
    coordinator: object
    locations: ContextLocations
    questions: QuestionStore | None = None
    action_digests: ActionDigests | None = None


def compose_context(application, locations: ContextLocations, settings: ContextSettings | None, *, instruct_roles,
                    coordinator, agent_names=None) -> ContextComposition:
    """Build each part once, without touching the disk. ``coordinator(uow)`` gives the principal ID of the coordinator or
    None, and ``agent_names(uow)`` the names of the active agents; both are asked again at every use."""
    for valid, message in (
            (isinstance(locations, ContextLocations), "Context composition needs the instance's ContextLocations"),
            (instruct_roles is not None and callable(coordinator),
             "Context composition needs instruct_roles and a coordinator(uow) lookup"),
            (agent_names is None or callable(agent_names), "The agent_names lookup must be agent_names(uow)")):
        if not valid:
            raise ValueError(message)

    def names():
        with application.database.read() as uow:
            return list(agent_names(uow))

    settings = settings or ContextSettings()
    runner, config = settings.resolve()
    context, limit = Context(locations.repository, locations.runtime), config.source_bytes
    pipeline = Pipeline(context, runner=runner, config=config, agent_names=agent_names and names)
    outcomes, executions = FilingOutcomes(), ExecutionFacts()
    queue = ContextQueueOperations(outcomes=outcomes, clock=settings.clock, executions=executions, max_content_bytes=limit)
    return ContextComposition(
        context, pipeline, outcomes, executions, queue, FilingPorts(queue, source_bytes=limit),
        GraphEdits(application, GraphEditPorts(context, source_bytes=limit, supervised_pipeline=pipeline),
                   roles=instruct_roles, coordinator=coordinator),
        settings, admit_revision, coordinator, locations, QuestionStore(locations.questions),
        ActionDigests(source_bytes=limit, clock=settings.clock))


class ContextServices:
    """The one worker of an instance, for its owner only: usage collection, the queue driver and the question outbox.

    It never initializes a Context: while that is not ready, inputs stay queued. ``subscribe_commit(listener)`` attaches a
    listener that gets one event per committed operation, and ``should_wake(event)`` says whether it may be Context work."""

    _driver = _collector = _driver_id = _loop = _outbox = _blocked = _gate = _collection_error = None
    _collection_failures = 0
    _recovered = False

    def __init__(self, composition: ContextComposition, database, locations: ContextLocations, *, programs, reader,
                 subscribe_commit, unsubscribe_commit, should_wake):
        if not all(map(callable, (subscribe_commit, unsubscribe_commit, should_wake))):
            raise ValueError("Context services need subscribe_commit, unsubscribe_commit and should_wake callables")
        self.composition, self.database, self.locations = composition, database, locations
        self.programs, self.reader, self.should_wake = programs, reader, should_wake
        self.subscribe_commit, self.unsubscribe_commit = subscribe_commit, unsubscribe_commit
        self._guard = threading.Lock()

    @property
    def running(self) -> bool:
        loop = self._loop
        return loop is not None and loop.running

    @property
    def driver(self) -> ContextQueueDriver | None:
        return self._driver

    @property
    def collector(self) -> ContextUsageCollector | None:
        return self._collector

    def build(self) -> str:
        """Register the driver principal and build the worker without starting it, once. Returns the principal's ID."""
        with self._guard:
            self._build()
            return self._driver_id

    def _build(self):
        if self._loop is not None:
            return
        parts, settings = self.composition, self.composition.settings
        driver_id = self._register()
        self._driver = ContextQueueDriver(
            self.database, parts.context, parts.pipeline, driver_id=driver_id, outcomes=parts.outcomes, programs=self.programs,
            coordinator=parts.coordinator, graph_authority=parts.graph_edits.authority, retry_delays=settings.retry_delays,
            later_retry_delays=settings.later_retry_delays)
        self._collector = ContextUsageCollector(
            self.database, parts.pipeline, driver_id=driver_id, lock_path=self.locations.locks / "context-usage.lock",
            page_size=settings.usage_page_size, max_pages=settings.usage_max_pages)
        if parts.questions is not None:
            self._outbox = QuestionOutbox(parts.context, parts.pipeline, parts.questions)
        self._driver_id = driver_id
        self._loop = ContextDriverLoop(self.recover, self.step, poll_seconds=settings.poll_seconds,
                                       max_backoff_seconds=settings.max_backoff_seconds)

    def _register(self):
        """Register the driver and the workers of both filing programs. An existing principal is never changed."""
        with self.database.transaction(operation="context_driver_register") as uow:
            principals = uow.repository("principals")
            installation = uow.repository("installation").get("service")
            require(installation is not None, "The installation identity is not recorded; Context progress is blocked",
                    "operation_unavailable")
            driver_id = driver_principal_id(installation["installation_id"])
            existing = principals.get(driver_id)
            if existing is None:
                principals.insert({"id": driver_id, "kind": "system", "display_name": "Context queue driver"})
            require(existing is None or existing["kind"] == "system" and existing["active"],
                    "The Context driver identity is occupied or disabled; it is not changed", "invalid_principal")
            authority = self.programs.authority
            require(authority is not None, "The Context filing authority is not installed", "operation_unavailable")
            for program in (FILE, INSTRUCT):
                worker_id = authority.worker_id(program, uow)
                if principals.get(worker_id) is None:
                    principals.insert({"id": worker_id, "kind": "system", "display_name": f"{program} worker"})
                authority.require_worker(worker_id, None, uow)
        return driver_id

    def start(self) -> dict:
        """What blocks Context progress is reported, not raised: other work does not depend on it."""
        with self._guard:
            if self.running:
                return {"status": "running"}
            try:
                self._build()
            except DomainError as error:
                self._blocked = {"code": error.code, "message": error.message}
                LOGGER.error("context_services_blocked code=%s", error.code)
                return {"status": "blocked", **self._blocked}
            self._blocked = None
            self.subscribe_commit(self._on_commit)
        # Outside the guard, so that ``stop`` does not wait for the recovery.
        return {"status": "started", "recovered": self._loop.start()}

    def stop(self, timeout: float = 5.0) -> dict:
        """Wait up to ``timeout`` seconds for the worker, which finishes the step it is in."""
        with self._guard:
            loop = self._loop
        if loop is None:
            return {"stopped": True, "in_flight": False}
        result = loop.stop(timeout)
        if result["stopped"]:
            self.unsubscribe_commit(self._on_commit)
        return result

    def wake(self) -> None:
        if self._loop is not None:
            self._loop.wake()

    def _on_commit(self, event):
        if self.should_wake(event):
            self.wake()

    def diagnostics(self) -> dict:
        loop, driver, state = self._loop, None, "not_started"
        if self._blocked or loop:
            state = "blocked" if self._blocked else "running" if self.running else "stopped"
        if self.driver is not None:
            try:
                driver = self.driver.diagnostics()
            except Exception as error:
                driver = {"error": type(error).__name__}
        return {"state": state, "blocked": self._blocked, "driver_id": self._driver_id, "context": self.reader.status(),
                "gate": self._gate, "loop": loop and loop.diagnostics(),
                "questions": self._outbox and self._outbox.diagnostics(),
                "collection": {"failures": self._collection_failures, "last_error": self._collection_error,
                               "collector": self.collector and self.collector.diagnostics()},
                "driver": driver}

    def recover(self) -> dict:
        """Settle what an earlier worker left behind, once the Context is ready. Starts no model and no new attempt."""
        return self._work(advance=False)

    def step(self) -> dict:
        """What the worker repeats. ``build`` must have run."""
        require(self.driver is not None, "The Context services have not been built", "operation_unavailable")
        self._collect()
        result = self._work(advance=True)
        self._collect()
        return result

    def _work(self, *, advance):
        context = self.reader.status()
        if context["status"] != "ready":
            status, reason = f"context_{context['status']}", context.get("reason")
            self._gate = {"status": status, "reason": reason}
            return {"status": "not_ready", "reason": status, "context": reason}
        self._gate, recovered, self._recovered = None, self._recovered, True
        try:
            if not (advance and recovered):
                result = self.driver.recover()
            return self.driver.process_next() if advance else result
        finally:
            self._deliver_questions()

    def _deliver_questions(self):
        if self._outbox is None:
            return
        try:
            self._outbox.drain()
        except Exception as error:
            kind = type(error).__name__
            self._outbox.last = {"status": "drain_failed", "failed": 1,
                                 "errors": [{"event_id": None, "stage": "drain", "error": kind}]}
            LOGGER.warning("context_question_drain_failed type=%s", kind)

    def _collect(self):
        try:
            self.collector.collect_next()
        except Exception as error:
            kind = type(error).__name__
            self._collection_failures += 1
            self._collection_error = {"type": kind, "message": str(error)[:300]}
            LOGGER.warning("context_usage_collection_failed type=%s", kind)
