"""Build one registry, policy resolver, and durable application for every adapter."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
import logging
import threading
import time

from qorqut import retired_operations, spend_approval
from qorqut.agents.operations import AgentOperations
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.catalog.operations import CatalogOperations
from qorqut.catalog.packages import Catalog
from qorqut.catalog.sources import load_sources
from qorqut.composition.assembly import host_assembly, open_database, require_additive_registrations, require_selected_storage
from qorqut.composition.catalog import builtin_registry, install_contribution
from qorqut.composition.review_exceptions import HOST_REVIEW_EXCEPTIONS
from qorqut.composition.files import FileTargetResolver, lock_paths
from qorqut.composition.policy import HOST_POLICY_RULES
from qorqut.composition.transactions import require_change_feed
from qorqut.extension_exports import ExportFolder
from qorqut.extension_private import PrivateFolder
from qorqut.extensions import NO_EXTENSIONS, ExtensionSet, arrange, installed_selection
from qorqut.instance_paths import InstancePaths
from qorqut_operations.background.authority import BackgroundAuthority
from qorqut_operations.storage.quiescence import BoundedWriter, KnownZeroWriters, RecoveryQuiescer, worker_alive
from qorqut.signoffs.ports import SignoffDomains, signoff_ports
from qorqut_operations.signoffs import SignoffService
from . import stopping
from .lifetime import LifetimeState, ServiceLifetime, ServiceStep
from .ownership import InstanceOwnership
from qorqut.transport.auth import human_global_capabilities
from qorqut_operations.application.engine import Application
from qorqut_operations.contracts import DomainError
from qorqut_operations.policy import PolicyResolver
from qorqut_operations.storage.admission import InstallationRecoveryLock, RecoveryAdmission
from qorqut_operations.storage.executor import PreparedFileExecutor
from qorqut_operations.storage.files import FileApplier


def once(call):
    """Run a reconcile duty once after it completes."""
    done = False

    def run(uow):
        nonlocal done
        if not done:
            result = call(uow)
            done = True
            return result
        return None
    return run


# The writer classes the host's recovery barrier must account for beyond the engine's own (background, Signoffs and
# browser): each has a real controller, or a zero-writer inventory verified against the composition,
# or the barrier refuses. ``context`` and ``history`` are required
# by contract: a composition that lacks them is incomplete, never an empty class. A selected extension's services are
# further named writers (``Runtime.extension_writers``) and required while the extension is selected; an absent
# extension adds no required writer.
RECOVERY_WRITERS = ("native_chat", "inbox_nudges", "activity", "schedule_engine",
                    "broadcast_dispatcher", "changes", "context", "history")
RECOVERY_REQUIRED = RECOVERY_WRITERS
# The refusal for each kind of open session the host writer inventory marks in the ``details`` of its own refusal.
OPEN_SESSION_REFUSALS = {"agent": "An agent session is open, so the backup did not start.",
                         "terminal": "A terminal session is open, so the backup did not start."}
# The runtime attribute behind a lifecycle step whose name differs from it.
STEP_ATTRIBUTES = {"context": "context_services", "history": "history_observer"}
BACKUP_WAIT_SECONDS = 20  # the most a recovery window waits for sessions that are being opened, before it stops anything


@dataclass
class Runtime:
    database: object
    root: Path
    workspace: Path
    registry: object
    resolver: object
    policy: object
    application: object
    agents: object
    catalog: object
    publisher: object
    domains: object
    file_applier: object
    signoffs: object
    locks: object = None  # the instance's explicit LockPaths
    background: object = None
    programs: object = None  # the one ProgramRegistry; frozen with the operation registry before traffic
    authority: object = None  # the one BackgroundAuthority bound to it
    signoff_domains: object = None  # the retained domains the Signoff ports resolve
    agentic_layer: object = None
    agentic_view: object = None
    extension_registry: object = None  # the installed extensions (``qorqut.extension_registry``); recorded at start
    extension_restarts: object = None  # restarts the sessions whose extensions in effect changed
    extension_setups: object = None  # runs the set-up of the installed extensions (``qorqut.extension_setup``)
    paid_lookups: object = None  # the door a contract extension's code buys paid outside lookups through
    contact_times: object = None  # the door it asks through when there was last contact with an address
    record_fields: object = None  # the door a contract extension's code sets measured values of its records through
    # By extension id, the ``GatedService`` of each service of a loaded contract extension, in place of its own.
    extension_gates: object = None
    agentic_inbox_bridge: object = None
    overseer_retention: object = None
    overseer: object = None
    inbox: object = None
    recovery_quiescer: object = None
    browser_access: object = None
    browser_manager: object = None
    browser_turns: object = None
    recovery_admin: object = None
    recovery_settler: object = None  # asks a writer that did not stop for a backup again (``recovery_settler``)
    maintenance_capture: object = None  # the nightly capture orchestrator, bound once by service composition
    focus: object = None
    activity: object = None
    broadcasts: object = None
    broadcast_dispatcher: object = None
    schedule_engine: object = None
    agent_worker: object = None  # The host worker of a server installation (bootstrap/handoff_worker.py); installed by service composition.
    terminal_backend: object = None
    managed_launch: object = None  # Prepares and launches managed sessions; installed once by service composition.
    terminals: object = None  # The assembled TerminalService (every entry point refuses in managed mode); installed once likewise.
    runtime_switch: object = None  # The owner's switch between managed sessions and terminals (native_chat/runtime_switch.py).
    background_operations: object = None
    checkpoints: object = None
    management: object = None
    private_conversations: object = None
    calendar: object = None
    owner_bootstrap: object = None
    workspaces: object = None
    changes: object = None
    native_chat: object = None
    # The expert sessions' owner surface over their store and runtime (``qorqut/expert_agents/``). Installed once by
    # service composition; its ``start``/``stop`` are the runtime's ``tick`` thread.
    expert_agents: object = None
    # On-call's owner surface over its runtime (``qorqut/oncall/``). Installed once by service composition; its ``start`` clears
    # what an earlier service left, its ``stop`` ends the session.
    oncall: object = None
    # The managed runtime: agents switched to a headless Claude session under a detached host. Started with ``native_chat`` (which
    # holds it too); it spawns nothing on start and never stops a host on stop, so hosts outlive this service.
    managed_runtime: object = None
    inbox_nudges: object = None
    reminders: object = None  # the shared host reminder service (also application.reminders)
    calendar_alerts: object = None  # time-critical owner reminders before calendar events (calendar/alerts.py)
    selection: ExtensionSet = NO_EXTENSIONS  # the owner's startup selection; fixed for the process
    extensions: object = MappingProxyType({})  # extension id -> installed Extension instance (one generic mapping)
    context_services: object = None  # the one Context lifecycle owner: inert until the host lifetime starts it
    history: object = None
    history_observer: object = None
    paths: InstancePaths | None = None  # the explicit component locations this runtime was assembled from
    # The service's configured origins, in the order it was given them (``--origin`` and ``QORQUT_SERVICE_ORIGINS``); the
    # dashboard's own address is the first. Empty when the service was assembled without any, as in a test composition.
    service_origins: tuple = ()
    running: set = field(default_factory=set, repr=False)  # services a completed start left running
    ownership: object = None  # the instance's one exclusive lifetime owner (service.ownership); taken by start()
    lifetime_state: object = field(default=None, repr=False)  # cached: ownership, incomplete services and phase
    recovery_controllers: dict = field(default_factory=dict, repr=False)  # name -> (service, BoundedWriter), kept across windows
    recovery_guard: object = field(default_factory=threading.Lock, init=False, repr=False)  # one recovery window at a time

    def agent_context(self, principal, *, diagnostic=False, **options):
        """Resolve the agent's invocation context (or, with ``diagnostic``, its runtime context) from the authenticated identity."""
        method = self.resolver.runtime_context if diagnostic else self.resolver.invocation_context
        return method(principal, **options)

    def extension_private(self, extension_id):
        """The private folder of one extension; nothing is created until its first write."""
        if self.paths is None:
            raise DomainError("invalid_configuration", "This runtime has no instance folder")
        return PrivateFolder(self.paths.instance_root, extension_id)

    def extension_exports(self, extension_id):
        """The save step of one extension for a file meant for the owner; nothing is created until its first save."""
        if self.paths is None:
            raise DomainError("invalid_configuration", "This runtime has no instance folder")
        return ExportFolder(self.paths, extension_id)

    @contextmanager
    def recovery_quiescence(self, *, look_first=False, closed_by="recovery_admin", backup_id=None, **kwargs):
        """Trusted recovery caller entrypoint; no boolean quiescence assertion. It yields the barrier's active proof
        (``RecoveryBarrierProof``). ``closed_by`` and ``backup_id`` go into the record of who closed the writes.

        Only the backend that owns the instance may enter: a window drains and freezes this process's writers and takes
        the installation lock, which a process that does not own the instance must not do. Everything happens on entry,
        not when the context manager is obtained, so one obtained before a later stop is judged by the ownership of the
        moment it is entered. One window at a time: a concurrent or recursive attempt is refused, before the inventory is
        touched or anything is refused, drained or frozen, and the guard is held until the proof is revoked and the thaw
        and restart have finished. The writer inventory is re-derived from the composition as it is now, so a service
        installed after assembly joins it.

        Before anything is stopped, sessions that are being opened are waited for (``session_starts_held``); with
        ``look_first`` a window that finds one is refused at once instead, and holds nothing back."""
        if self.recovery_quiescer is None:
            raise DomainError("recovery_not_quiescent", "Recovery writer barrier is not installed")
        if not self.recovery_guard.acquire(blocking=False):
            raise DomainError("recovery_not_quiescent", "Another recovery window is in progress", retryable=True)
        try:
            if self.ownership is None or not self.ownership.held:
                raise DomainError("recovery_not_quiescent", "Recovery requires this backend to own the instance")
            self.ownership.verify()
            self.sync_recovery_writers()
            self.recovery_quiescer.refuse_replaced()    # before the look for sessions, which can hold a backup up all night
            kwargs = self.refuse_open_sessions(**kwargs)
            if self.recovery_quiescer.maintenance_gate is not None:
                self.recovery_quiescer.maintenance_gate.window = (closed_by, backup_id)
            with self.session_starts_held(look_first, kwargs) as kwargs:
                quiescer = self.recovery_quiescer
                before = quiescer._generation       # moves before the barrier's first step
                try:
                    with quiescer.quiesce(**kwargs) as proof:
                        yield proof
                except DomainError as error:
                    if (quiescer._generation != before or not quiescer.admission.shutting_down
                            or error.code == "database_replaced"):     # this one has stopped the services
                        raise
                    # A stop began, perhaps during the wait above, and the barrier has touched nothing: no failure of a backup.
                    raise DomainError("service_stopping", "Qorqbot is stopping, so the backup did not start.") from error
        finally:
            self.recovery_guard.release()

    @contextmanager
    def session_starts_held(self, look_first, kwargs):
        """Hold new session work back (the ``backup`` hold) and let what is in flight end before the barrier stops anything.
        The barrier's stop of Chat fails when a session start outlives it, and a failed stop inside the barrier ends the
        backup and pauses changes until Chat has stopped. Such a start is refused here instead, with the retryable ``sessions_opening``. A start
        that ended meanwhile has usually left an open session, so those are asked for again. It yields the barrier's arguments
        with the time that is left; the hold is removed on every way out, and what was kept then runs."""
        work = getattr(self.native_chat, "session_work", None)
        timeout = kwargs.get("timeout", 30)
        if work is None or type(timeout) is not int or not 1 <= timeout <= 600:
            yield kwargs  # no session work is composed, or the barrier refuses this timeout before it stops anything
            return
        opening = DomainError("sessions_opening", "An agent session is still being opened, so the backup did not start.",
                              retryable=True)
        began = time.monotonic()
        limit = min(BACKUP_WAIT_SECONDS, timeout)
        if not look_first:
            work.hold("backup")
        elif not work.hold_if_idle("backup", limit):
            raise opening
        try:
            try:
                work.wait(max(0.0, limit - (time.monotonic() - began)))
            except TimeoutError as error:
                raise opening from error
            yield self.refuse_open_sessions(**{**kwargs, "timeout": max(1, int(timeout - (time.monotonic() - began)))})
        finally:
            work.release("backup")

    def refuse_open_sessions(self, **kwargs):
        """Ask the host writer inventory for open sessions before the barrier stops anything, and refuse the window when
        one is open or the inventory cannot be read. The look only reads. It returns the barrier's arguments, with the time
        that is left. The barrier asks again itself, once its boundary is closed."""
        writers = self.recovery_quiescer.host_writers
        timeout = kwargs.get("timeout", 30)
        if writers is None or type(timeout) is not int or not 1 <= timeout <= 600:
            return kwargs  # the barrier refuses both before it stops anything
        began = time.monotonic()
        try:
            writers.inventory_and_freeze(timeout=timeout)
        except Exception as error:  # what cannot be read is not proved free
            opened = (error.details or {}).get("open_session") if isinstance(error, DomainError) else None
            if opened:
                raise DomainError("agent_sessions_open", OPEN_SESSION_REFUSALS[opened], retryable=True) from error
            raise DomainError("session_inventory_unavailable",
                              "Open agent sessions could not be checked, so the backup did not start.", retryable=True) from error
        return {**kwargs, "timeout": max(1, int(timeout - (time.monotonic() - began)))}

    def sync_recovery_writers(self):
        """Complete the barrier's inventory from the lifetime steps: every writer class has a controller over the very
        stop adapter and start the lifetime uses, or (for a class whose service is optional and absent) a zero-writer
        inventory re-verified when the barrier runs. A required class that is not composed gets nothing, so the
        barrier refuses; a missing attribute is never read as an empty class. Controllers are kept across windows so
        what was running before a failed one is still resumed by a later one."""
        lifetime = self.lifetime()
        steps = {step.name: step for step in lifetime.steps}
        writers = self.recovery_quiescer.writers
        # The barrier drains in the lifetime's own stop order (producers of external effects first) and resumes in reverse.
        mine = (*RECOVERY_WRITERS, *self.extension_writers())
        for name in [*writers]:
            if name in mine:
                del writers[name]
        for name in (name for name in lifetime.stop_order if name in mine):
            step = steps[name]
            if step.installed:
                cached = self.recovery_controllers.get(name)
                if cached is None or cached[0] is not step.service:
                    controller = BoundedWriter(step.service, name, stop=lambda writer, timeout, step=step: step.drain(timeout),
                                               running=step.running or worker_alive, start=lambda writer, step=step: step.start())
                    cached = self.recovery_controllers[name] = (step.service, controller)
                writers[name] = cached[1]
            elif step.required:
                self.recovery_controllers.pop(name, None)
            else:
                attribute = STEP_ATTRIBUTES.get(name, name)
                writers[name] = KnownZeroWriters(name, verify=lambda attribute=attribute: getattr(self, attribute, None) is None)
        return self.recovery_quiescer

    def extension_services(self):
        """The service declarations of the selected extensions, in id order. A loaded contract extension's services are
        its gated ones (``extension_gates``), which run only while the extension is ready and in effect for an agent."""
        gates = self.extension_gates or {}
        return tuple(declaration for extension in self.selection.extensions
                     for declaration in ((gate.declaration() for gate in gates[extension.id]) if extension.id in gates
                                         else extension.services()))

    def extension_writers(self):
        """The lifecycle names of the selected extensions' services: required recovery writers of the barrier."""
        return tuple(declaration.name for declaration in self.extension_services())

    def register_recovery_writers(self, *, host_writers, browser_writers=None):
        """Install trusted controller ports; caller-provided booleans are rejected."""
        if self.recovery_quiescer is None:
            raise DomainError("recovery_not_quiescent", "Recovery writer barrier is not installed")
        if host_writers is None or not callable(getattr(host_writers, "inventory_and_freeze", None)):
            raise TypeError("Recovery requires a concrete legacy-host inventory controller")
        if browser_writers is None or not callable(getattr(browser_writers, "drain", None)):
            raise TypeError("Recovery writers must implement bounded drain, including known-zero inventories")
        self.recovery_quiescer.host_writers = host_writers
        self.recovery_quiescer.browser_writers = browser_writers

    def require_authority(self):
        """Per-use gate for operational access: this is the instance's one database, and writes are not paused.

        The engine validated the stored target identity and the actual schema when the store was opened
        (``validate_target`` repeats that at start); there is no migration marker to consult."""
        if self.paths is None or self.database.path != self.paths.database:
            raise DomainError("authority_invalid", "The operational database is not the selected instance database")
        with self.database.read() as uow:
            state = uow.repository("maintenance_state").get("service")
            if state and state["state"] != "open":
                raise DomainError("maintenance", "Operational access is paused for maintenance", retryable=True)

    def validate_target(self):
        """Re-validate the stored target (identity and exact schema inventory) before serving, then the gate above."""
        self.database.open_existing()
        try:
            self.require_authority()
        except DomainError as error:
            from qorqut.storage.maintenance_gate import advice
            if error.code != "maintenance" or not (text := advice(self.paths)):
                raise
            raise DomainError(error.code, "Qorqbot does not start. " + text, retryable=error.retryable) from error

    def freeze_registry(self):
        """End trusted registration: no operation can be declared or installed and no program registered once the
        runtime serves traffic."""
        self.registry.freeze()
        if self.programs is not None:
            self.programs.freeze()
        return self

    def lifetime(self):
        """The one ordered owner of this runtime's services, built from what the assembly installed and sharing the
        runtime's cached ``LifetimeState`` (ownership, incomplete services, phase).

        ``Runtime.start`` and ``Runtime.stop`` are its only entrypoints. The start order is the retained required one
        (chat, activity, Signoffs, background, ...); the stop order is the retained drain order, which
        stops the owner-visible writers first and the Signoff writer last. An optional service
        that this composition does not install is recorded with its existing reason rather than silently omitted.
        The Context services (``context_services``) and the history observer (``history_observer``) are read with
        ``getattr`` and absent until composed; each stops only by its own typed evidence (``service.stopping``)."""
        def step(name, service, start=None, stop=None, absent=None, **options):
            return ServiceStep(name, service, (lambda: start(service)) if start else None, stop, absent, **options)

        def undo_cut_off_backup():
            from qorqut.storage.maintenance_gate import reopen_after_cut_off
            reopen_after_cut_off(self.paths, self.database, self.ownership)

        def prepare_target():
            self.ownership.verify()
            self.validate_target()
            # Offline copies may use DELETE journals. Restore concurrent reads
            # before admission or any background writer, never during assembly.
            self.database.enable_wal()

        def finish_retired_moves():
            # An upgrade that committed but died before moving the retired agents' folders finishes the moves at the next start.
            from qorqut.migration import retire_permanent_workers
            retire_permanent_workers.finish_moves_at_start(self.database, self.paths)

        def prepare_browser_turns():
            # Expire browser turns before workers can reacquire a persisted queue. This is recovery bookkeeping
            # only; it never starts a model or watcher.
            if self.browser_turns:
                with self.database.transaction(operation="browser.turn.recover") as uow:
                    self.browser_turns.recover(uow)

        def register_public_ids():
            # Six characters for every record that already reaches agents. It is idempotent: a second start registers
            # nothing, and a record named lazily (the first time it is shown) is never renamed.
            from qorqut.storage.public_ids import backfill
            backfill(self.database)

        def ensure_project_work_folders():
            # The work folder of every registered project: creation makes it for a new project, and this step gives it
            # to the projects a store already held. It is idempotent: a second start makes nothing, and a folder that
            # already exists is left exactly as it is.
            from qorqut.storage.project_folders import ensure_work_folders
            ensure_work_folders(self.database, self.paths)

        def recover_editor():
            if self.agentic_layer is not None:
                try:
                    from qorqut.agentic.editor_recovery import recover
                    recover(self.agentic_layer)
                except Exception:
                    logging.getLogger(__name__).exception('Editor recovery failed at startup')

        def sync_extensions():
            # Record the installed extensions and copy their plugin parts, once the instance is owned and writable.
            if self.extension_registry is not None:
                self.extension_registry.sync(self.database, self.agentic_layer, root=self.paths.installed_extensions)
                # A newly recorded extension whose private folder already holds a set-up reports what its set-up knows, as
                # an install that finds a kept private folder does. Only the private folder is read; no service is asked.
                if self.extension_setups is not None:
                    self.extension_setups.kept_new()
                    # The agents that held ``manage_gmail`` before Google came under the contract are switched on for it, and
                    # those that held ``manage_fastmail`` before Fastmail did are switched on for Fastmail.
                    for module, failed in (("google_carry_over", "google_switches_failed"),
                                           ("fastmail_carry_over", "fastmail_switches_failed")):
                        try:
                            from importlib import import_module
                            import_module(f"qorqut.bootstrap.{module}").apply_switches(
                                self.paths.instance_root, self.database, self.extension_registry)
                        except Exception:  # noqa: BLE001 - the marker stays and the next start tries again
                            logging.getLogger(__name__).warning(failed)
                # The worker of the extension change program, then the result of a change applied at this start to the
                # one who asked.
                with self.database.transaction() as uow:
                    self.extension_tools.register_worker(uow)
                from qorqut.bootstrap.extension_change import finish
                finish(self.paths, report=self.extension_tools.report)

        def register_nightly_worker():
            # Setup makes an installation's workers before the nightly backup's program exists in that process, so a fresh
            # installation, and an older one, gets this worker here. An existing worker stays as it is, a disabled one too.
            # It makes no schedule.
            if self.maintenance_capture is not None:
                with self.database.transaction(operation="maintenance.register-worker") as uow:
                    self.authority.register_worker("maintenance.nightly", uow)

        def start_chat(chat):
            chat.start()
            # The sessions whose extensions changed at this start can be restarted now that the opener can open them.
            if self.extension_restarts is not None:
                self.extension_restarts.release()

        def thread_running(attribute):
            return lambda service: bool(getattr(service, attribute, None) and getattr(service, attribute).is_alive())

        stop_with_timeout = stopping.void(lambda x, timeout: x.stop(timeout=timeout))
        stop_without_timeout = stopping.void(lambda x, timeout: x.stop())

        def extension_step(declaration):
            return ServiceStep(declaration.name, declaration.service, lambda: (declaration.start or (lambda x: x.start()))(declaration.service),
                               declaration.stop or stop_with_timeout, None, declaration.timeout, True, "writer", declaration.running)
        steps = (
            step("native_chat", self.native_chat, start_chat, stopping.void(lambda x, timeout: x.stop_observer(timeout=timeout)),
                 "no native chat", required=True, running=lambda x: worker_alive(x.backend), timeout=20),
            # The expert sessions' tick: their runtime reads each open host's new events and syncs the session's name,
            # summary and reply mark. Installed by service composition; absent in a bare assembled runtime.
            step("expert_agents", self.expert_agents, lambda x: x.start(), stop_with_timeout,
                 "expert agents are not composed", running=thread_running("thread")),
            # On-call's watcher thread. A start never resumes a session; a stop ends the one that is active.
            step("oncall", self.oncall, lambda x: x.start(), stop_with_timeout,
                 "On-call is not composed", running=thread_running("thread")),
            # Advisory inbox notices to running native sessions; independent of any Chat view. It only sends through the
            # native input arbiter and never starts, resumes or stops an agent.
            step("inbox_nudges", self.inbox_nudges, lambda x: x.start(), stop_with_timeout, "no inbox nudges", required=True),
            step("activity", self.activity, lambda x: x.start(), stop_without_timeout, "no agent activity", required=True),
            step("signoffs", self.signoffs, lambda x: x.start(), stop_with_timeout, required=True, recovery="engine"),
            step("background", self.background, lambda x: x.start(), stop_with_timeout, "background service is not attached",
                 recovery="engine", running=lambda x: x.is_running()),
            # The shared Context driver loop (lane B's ``runtime.context_services``): recovers mechanically on start and
            # reports ``{"stopped", "in_flight"}`` on stop; only a stop with nothing in flight is a stop.
            step("context", getattr(self, "context_services", None), lambda x: x.start(),
                 stopping.context_loop(lambda x, timeout: x.stop(timeout=timeout)), "the shared Context services are not composed",
                 required=True, running=lambda x: bool(x.running)),
            # The host worker that repairs session bindings, delivers hook follow-ups and keeps the handoff state bounded. It holds
            # the host's supervisor lock while it runs and writes no SQLite row itself (it calls this service over loopback), so it
            # is a caller of the recovery barrier, never drained by it, and it stops before the services it depends on.
            step("agent_worker", self.agent_worker, lambda x: x.start(), stop_with_timeout,
                 "no host worker: this is not a server installation", timeout=15, recovery="caller",
                 running=thread_running("thread")),
            step("schedule_engine", self.schedule_engine, lambda x: x.start(), stop_with_timeout,
                 "no schedule engine", required=True, running=thread_running("thread")),
            step("broadcast_dispatcher", self.broadcast_dispatcher, lambda x: x.start(), stop_with_timeout,
                 "no broadcast dispatcher", running=thread_running("thread")),
            # Retain the old ordering boundaries for installed extensions. These
            # absent steps neither install nor start a sandbox or preview host.
            step("sandbox", None, absent="project sandbox is not installed"),
            step("previews", None, absent="private previews are not installed"),
            # Do not stop/restart other writer services beneath a capture that is still completing its verified
            # thaw and maintenance restore: recovery administration drains before the services it quiesces (``stop_order``).
            # It is the barrier's own caller, so the barrier never drains it.
            step("recovery_admin", self.recovery_admin, lambda x: x.start(), stop_with_timeout,
                 "no private recovery configuration", recovery="caller"),
            step("changes", self.changes, lambda x: x.start_external_writer_ticker(self.database.dedicated_connection),
                 stop_without_timeout, "no change feed", required=True, running=thread_running("_ticker_thread")),
            # The operational history observer (a later composition step): single worker, ``ObserverStop`` evidence.
            step("history", getattr(self, "history_observer", None), lambda x: self._start_history(),
                 stopping.history_observer(lambda x, timeout: x.stop(timeout)), "operational history is not composed",
                 required=True, running=lambda x: x.state().started and not x.state().stopping),
            # It starts the services that a failed window stopped, so a stop of Qorqbot ends it before it touches any of them.
            step("recovery_settler", self.recovery_settler, lambda x: x.start(), stop_with_timeout, "no recovery settler",
                 timeout=15, recovery="caller"),
            # The nightly maintenance capture runs outside the background worker the barrier drains: it enters the barrier
            # from its own thread, so like recovery administration it is a caller the barrier never joins, and it reports
            # ``{"stopped", "in_flight"}`` on stop. Started last, it is unwound first.
            step("maintenance_capture", self.maintenance_capture, lambda x: x.start(),
                 stopping.capture_service(lambda x, timeout: x.stop(timeout=timeout)), "nightly capture is not bound",
                 recovery="caller", running=lambda x: bool(x.running)))
        # The recovery orchestrators drain first: an in-flight capture or thaw owns the services and resources below it.
        stop_order = ("recovery_admin", "maintenance_capture", "recovery_settler", "agent_worker", "context", "history", "inbox_nudges",
                      "expert_agents", "oncall", "native_chat", "schedule_engine", "broadcast_dispatcher", "activity", "changes",
                      "previews", "sandbox", "background", "signoffs")
        # A selected extension's services join at the start-before and stop-before anchors they name. Each is a required
        # recovery writer: it drains and resumes through the same stop adapter and start the lifetime uses.
        steps, stop_order = arrange(steps, stop_order, self.extension_services(), extension_step)
        if self.lifetime_state is None:
            self.lifetime_state = LifetimeState(ownership=self.ownership, running=self.running)
        return ServiceLifetime(
            self.database, self.application.writer_admission, prepare_target,
            (finish_retired_moves, prepare_browser_turns, lambda: self.application.file_executor.recover_at_start(self.application),
             self.signoffs.recover_at_start, recover_editor, sync_extensions,
             register_nightly_worker, register_public_ids, ensure_project_work_folders),
            steps, stop_order, self.lifetime_state, before=undo_cut_off_backup)

    def start(self):
        """Take instance ownership, validate the target and maintenance state, admit mutations, reconcile prepared effects,
        then start the services in order. Mutation admission is refused from assembly until then, and again from the
        moment a start fails. A failed start unwinds only the services this attempt started, with proof, and keeps SQLite
        and ownership for any it cannot prove. Starting a running runtime verifies its ownership and does nothing else."""
        self.lifetime().start()
        return self

    def _start_history(self):
        from qorqut.operations_history.composition import start
        start(self)

    def own_instance(self):
        """The owned entry without services: ownership, then target validation, then mutation admission. For the CLI
        preparation and checks that need a writable instance; ``release_instance`` ends it."""
        self.lifetime().own()
        return self

    def release_instance(self):
        """End ``own_instance`` (no service was started): refuse mutations again and release ownership."""
        self.lifetime().release()

    @contextmanager
    def owned_preparation(self):
        """The explicitly owned CLI preparation path: no service is started, and the instance is given back."""
        self.own_instance()
        try:
            yield self
        finally:
            self.release_instance()

    def stop(self):
        """Refuse new work, drain the services, then seal admission and close SQLite and release ownership. Raises
        ``ShutdownIncomplete`` (database open, ownership kept) if any writer drain failed or could not be proved."""
        return self.lifetime().stop()


SERVICES_DO_NOT_FIT = ("Its background services could not be added: a name is already taken, or it names a step to run "
                      "before that this Qorqbot does not have.")


class _Declared:
    """A service declaration standing in for its gate while the lifetime is arranged as a check."""

    def __init__(self, declaration):
        self._declaration = declaration

    def declaration(self):
        return self._declaration


def build_runtime(workspace, *, paths, database=None, worker_profiles=None,
                  job_consequence_verifier=None, global_capabilities_provider=human_global_capabilities,
                  job_programs=None, register_domains=None, context=None, extensions=None, extension_code=True,
                  make_tables=False):
    """Compose the retained host over the Operations engine for the instance named by ``paths``.

    The operational root is ``paths.operations`` and the database only ``paths.database``: an already initialised
    target store, validated (never created or converted) by the engine. ``workspace`` is the absolute owner-controlled
    protected configuration and package-source base, not a source, database, project folder or agent-workspace locator.
    The returned registry is still open for the service assembler's last trusted registrations; whoever serves
    traffic calls ``Runtime.freeze_registry`` first.

    The Context is composed here, once and inertly (``qorqut_context.integration.service`` through the host adapter
    ``qorqut.shared_context.service``): one queue, the filing and graph-edit ports over it, and one ``Context``/``Pipeline`` over the instance's Context locations. ``context`` is the optional
    ``ContextSettings`` (an injected runner and/or the library's ``RunnerConfig``); without it the library defaults apply.
    ``runtime.context_services`` is its lifecycle owner, which the host lifetime starts only once it owns the instance.

    ``extensions`` is the owner's startup ``ExtensionSet`` (``qorqut.extensions.select``); omitted, it is read from the
    trusted installation configuration. The selected storage is part of the target fingerprint, so a supplied ``database``
    must have been opened for exactly this selection. Every selected extension is installed once, here, on the still
    open registry: ``freeze_registry`` is the caller's.

    ``make_tables=True`` (the service's start, and the runtime tests) makes the tables of the loaded contract extensions
    whose declared tables add to the store's record, before the store is opened (``bootstrap.extension_tables.make``),
    so it needs ``database=None``; an extension whose tables cannot be made is refused and Qorqbot starts without it.
    Every other caller keeps ``False`` and writes nothing: a loaded extension whose tables are missing is then refused
    for that run, as the open finds the store without them."""
    from qorqut_operations.background.programs import ProgramRegistry

    if not isinstance(paths, InstancePaths):
        raise DomainError("invalid_configuration", "Assembly requires the explicit instance paths")
    from qorqut.bootstrap.extension_install import require_complete
    require_complete(paths)
    if not Path(workspace).is_absolute():
        raise DomainError("invalid_configuration", "The protected configuration workspace must be an absolute path")
    job_programs = job_programs if job_programs is not None else ProgramRegistry()
    workspace = Path(workspace).resolve()
    selection = installed_selection() if extensions is None else extensions
    if not isinstance(selection, ExtensionSet):
        raise DomainError("invalid_configuration", "Extensions are the owner's startup selection")
    from qorqut import extension_registry
    # Extensions that follow the contract are found next to today's selection; an id selected both ways is refused.
    version, platform = extension_registry.app_version(), extension_registry.current_platform()
    found = extension_registry.discover(
        paths, selected=selection.ids, app_version=version, platform=platform,
        # The names come from this installation's own package map, wherever the app's files are.
        shipped=lambda: extension_registry.contract.skill_names_of(load_sources(workspace, paths=paths)))
    configured = selection
    # The code part of each fine folder joins the selection; only its factory and its catalog run here. With no such
    # folder the selection and the import path are as they were. A command that needs no extension code (``seed_instance``)
    # passes ``extension_code=False`` and loads none.
    loaded = {}
    from qorqut.composition.extension_tables import recorded
    if make_tables and database is not None:
        raise DomainError("invalid_configuration", "Tables are made only before the store is opened here")
    if extension_code:
        found, selection, loaded = extension_registry.load_code(found, selection, recorded=recorded(paths.database))
    tables_refused = set()
    if make_tables:
        from qorqut.bootstrap.extension_tables import make
        for ext_id, finding in make(paths, selection, loaded).items():
            found, selection, loaded = extension_registry.unload(found, selection, loaded, ext_id, finding)
            tables_refused.add(ext_id)
    elif any(item.tables is not None for item in loaded.values()):
        # Without the step, tables that are not in the store cannot be opened; those extensions sit this run out.
        for ext_id in [ext_id for ext_id, item in loaded.items() if item.tables is not None]:
            found, selection, loaded = extension_registry.unload(
                found, selection, loaded, ext_id, extension_registry.TABLES_AT_NEXT_START)
            tables_refused.add(ext_id)
    for ext_id, provider in extension_registry.failed_dependents(found, tables_refused).items():
        found, selection, loaded = extension_registry.unload(
            found, selection, loaded, ext_id, extension_registry.NEEDS_FAILED.format(provider))
    from qorqut.agentic.installation import RecoveryPendingError, open_installation
    try:
        agentic_layer, agentic_view = open_installation(paths, configured.ids)
    except DomainError as error:
        if make_tables:     # the service's own start
            if isinstance(error, RecoveryPendingError):
                # The command it names locks the lifetime lock file and never creates it; a copy can lack the file.
                _take_and_release_ownership(paths, refuse_held=False)
            elif getattr(error.__cause__, "code", None) == "lock_timeout":
                # The command that finishes an interrupted change holds both locks while it works.
                _take_and_release_ownership(paths, refuse_held=True)
        raise
    if database is None:
        from qorqut.service.changes import ChangeFeed
        database = open_database(paths, host_assembly(ChangeFeed(), selection, tables=recorded(paths.database)))
    else:
        if database.path != paths.database:
            raise DomainError("invalid_configuration", "The database is not the selected instance database")
        database = database.open_existing()
        require_selected_storage(database.assembly, selection, tables=recorded(paths.database))
    from qorqut import extension_index
    offered = extension_index.offered(extension_index.app_index(paths), found, app_version=version, platform=platform)
    installed = extension_registry.ExtensionRegistry(found, changes=require_change_feed(database.assembly.change_publisher),
                                                     code=loaded, offered=offered)
    if selection:
        # The mail accounts, calendar providers and native connections of a contract extension, and the new events of its
        # inbox sources, count only while it is ready, asked at each use; today's extensions always count.
        selection.bind_readiness(installed.contributes)
    return compose_runtime(workspace, paths=paths, database=database, selection=selection, agentic_layer=agentic_layer,
                           agentic_view=agentic_view, registry=builtin_registry(configured), worker_profiles=worker_profiles,
                           job_consequence_verifier=job_consequence_verifier,
                           global_capabilities_provider=global_capabilities_provider, job_programs=job_programs,
                           register_domains=register_domains, context=context, extension_registry=installed)


def _take_and_release_ownership(paths, *, refuse_held):
    """For a start that is refused anyway: take instance ownership and release it at once, which leaves the lifetime lock
    file in place. ``refuse_held`` answers ``instance_in_use`` when another holds it, in place of the caller's refusal."""
    try:
        InstanceOwnership(paths).acquire().release()
    except DomainError as error:
        if refuse_held and error.code == "instance_in_use":
            raise


def compose_runtime(workspace, *, paths, database, selection, agentic_layer, agentic_view, registry, worker_profiles=None,
                    job_consequence_verifier=None, global_capabilities_provider=human_global_capabilities,
                    job_programs, register_domains=None, context=None, extension_registry=None):
    """The inert common composition body of ``build_runtime``: everything after the explicit inputs are validated and the
    store is opened. ``registry`` is the still open operation registry the host then registers every handler on; the
    ordinary runtime passes the strict target registry. ``database`` is whatever store the caller opened for its own
    exact composition (``build_runtime`` validates it against the selected target). Nothing here starts a service,
    takes ownership or admits a mutation. ``extension_registry`` is the installed extensions found at this start; their
    records are written by ``Runtime.start``."""
    root, workspace = paths.operations, Path(workspace).resolve()
    from qorqut.dashboard_preferences import apply_operational_timezone
    apply_operational_timezone(paths.runtime)      # the owner's saved timezone, before anything reads the clock
    from qorqut.bootstrap.email_guidance import validate_package as validate_email_guidance_package
    core_validators = {"email-management": validate_email_guidance_package}
    require_additive_registrations(database.assembly, selection, core_validators)
    changes = require_change_feed(database.assembly.change_publisher)
    from qorqut import attention_queue
    attention_queue.watch(changes, selection)       # before any request: the owner's attention tags follow these tables
    locks = lock_paths(paths)
    catalog = Catalog(database, paths.runtime, registry)
    resolver = AgentConfigResolver(database, paths, registry, catalog=catalog, native_connections=selection.native_connections,
        plugin_handlers={**core_validators, **selection.package_validators})
    resolver.agentic_view = agentic_view
    resolver.extensions = extension_registry
    if agentic_view is not None:
        agentic_view.extensions = extension_registry
        if extension_registry is not None:
            extension_registry.view = agentic_view
    from qorqut.agentic.access import AgenticAccess
    AgenticAccess(resolver, agentic_view).register(registry)
    if global_capabilities_provider is human_global_capabilities:
        from functools import partial
        global_capabilities_provider = partial(human_global_capabilities, additional=selection.global_capabilities)
    policy = PolicyResolver(registry, resolver, rules=HOST_POLICY_RULES, worker_profiles=worker_profiles,
        job_consequence_verifier=job_consequence_verifier, human_global_capabilities=global_capabilities_provider)
    from qorqut.service.recovery_settler import RecoverySettler
    from qorqut.storage.maintenance_gate import RecordedGate
    installation_recovery_lock = InstallationRecoveryLock(locks.recovery)
    # Mutations are refused from assembly: only the owned startup path (ownership, then target validation) admits them.
    recovery_admission = RecoveryAdmission(installation_lock=installation_recovery_lock, serving=False)
    def environment_file(resource):
        from .environment_write import file_target
        return file_target(runtime, resource)

    # One ProgramRegistry and the one BackgroundAuthority that derives its worker identities and bounds their output.
    authority = BackgroundAuthority(database, job_programs)
    # File targets are resolved lazily: the document, environment, artifact and agent-bootstrap resolvers exist only
    # once the Application and its domains do, but the Signoff service applies through the sealed applier.
    file_targets = FileTargetResolver(lambda resource: domains.resolve_file_target(resource))
    file_targets.register("project_environment_files", lambda resource: environment_file(resource))
    file_targets.register("artifact_files", lambda resource: publisher.resolve_file_target(resource))
    file_targets.register("agent_bootstrap_files", lambda resource: agents.resolve_file_target(resource))
    file_applier = FileApplier(database, file_targets.seal(), locks=locks)
    # The Signoff service names itself the Application's stager and binds to it once. Its ports resolve the retained
    # management and Focus domains at call time; they are bound as soon as those exist (below).
    signoff_domains = SignoffDomains()
    # A Signoff stored under the name a tool had before it was renamed keeps the narrowing and the outcome of its tool.
    signoffs = SignoffService(database, signoff_ports(signoff_domains,
                                                      private_signoffs=retired_operations.with_retired_names(selection.private_signoffs),
                                                      outcomes=retired_operations.with_retired_names(selection.signoff_outcomes)),
                              locks=locks, file_applier=file_applier)
    application = Application(database, registry, policy=policy, signoffs=signoffs,
                              context_resolver=policy.refresh_context, writer_admission=recovery_admission,
                              review_exceptions=HOST_REVIEW_EXCEPTIONS)
    signoffs.bind(application)
    application.file_executor = PreparedFileExecutor(database, file_applier, writer_admission=recovery_admission)
    install_contribution(registry, signoffs.contribution())
    # The owner's spending rule: one operation that only exists to be named by a paid tool's ``prepare``. It is
    # registered once here, before any extension is installed, so a paid tool may name it from its first call.
    spend_approval.register(application.registry)
    agents = AgentOperations(resolver)
    agents.register(registry, application, extension_capabilities=selection.global_capabilities)
    publisher = CatalogOperations(catalog, sources=load_sources(workspace, paths=paths))
    publisher.register(registry, application)
    from qorqut.shared_context.service import ContextServices, compose_context
    composed = compose_context(application, paths, context)
    if register_domains is None:
        from qorqut.domains import register_project_domains
        register_domains = register_project_domains
    domains = register_domains(registry, application, paths, catalog=catalog, agent_resolver=resolver, job_programs=job_programs,
                               filing=composed.filing, graph_edits=composed.graph_edits, queue=composed.queue,
                               on_revision=composed.on_revision, extensions=selection)
    if extension_registry is not None and getattr(domains, "tasks", None) is not None:
        from qorqut.extension_records import HostRecordTypes
        domains.tasks.record_types = HostRecordTypes(extension_registry)

    from qorqut.inbox.service import InboxService
    # The new-mail notes come from the email engine, the built-in extension ``mail``, whose inbox source is in the selection's.
    inbox = InboxService(application, domains, resolver=resolver, sources=selection.sources).register()
    from qorqut.management import ManagementService
    management = ManagementService(application, inbox=inbox).register()
    resolver.management = management
    from qorqut.browser.turns import BrowserTurnQueue
    runtime = Runtime(database, root, workspace, registry, resolver, policy, application,
                   agents, catalog, publisher, domains, file_applier, signoffs, inbox=inbox, management=management,
                   agentic_layer=agentic_layer, agentic_view=agentic_view, extension_registry=extension_registry,
                   programs=job_programs, authority=authority, signoff_domains=signoff_domains,
                   paths=paths, locks=locks,
                   browser_turns=BrowserTurnQueue(),
                   ownership=InstanceOwnership(paths),
                   # The background slot is a zero-writer inventory only while no background service is attached (the
                   # check is made each time the barrier runs); attaching one replaces it with a real controller.
                   recovery_quiescer=RecoveryQuiescer(database, admission=recovery_admission,
                                                     background=KnownZeroWriters("background", verify=lambda: runtime.background is None),
                                                     signoffs=BoundedWriter(signoffs, "signoffs"),
                                                     installation_lock=installation_recovery_lock,
                                                     maintenance_gate=RecordedGate(database, paths),
                                                     required=RECOVERY_REQUIRED),
                   selection=selection, extensions=selection.instances())
    from qorqut.expert_agents.messages import ExpertMessages
    ExpertMessages(runtime).register()
    runtime.recovery_settler = RecoverySettler(runtime.recovery_quiescer)
    from qorqut.browser.access import BrowserAccess
    runtime.browser_access = BrowserAccess(runtime)
    from qorqut.browser.operations import register_agent_browser_management, register_browser_operation
    register_browser_operation(runtime)
    register_agent_browser_management(runtime)
    from qorqut.browser.agent_browsers import AgentBrowserManager
    runtime.browser_manager = AgentBrowserManager(runtime)
    runtime.changes = changes
    from qorqut.operations_history.composition import bind as bind_history
    bind_history(runtime)
    runtime.context_services = ContextServices(composed, database, paths, programs=job_programs, reader=domains.shared_context,
                                               changes=changes)
    from qorqut.inbox.broadcasts import Broadcasts
    runtime.broadcasts = Broadcasts(inbox).register()
    from qorqut.native_chat.chat import NativeChat
    from qorqut.overseer.retention import Retention
    runtime.overseer_retention = Retention(runtime)
    # The managed runtime reads ``runtime.paths`` and, when it opens a session, ``runtime.managed_launch`` (installed later by service
    # composition, read at that moment); the session probe, input arbiter and backend share it through ``NativeChat``.
    from qorqut.managed_runtime.manager import ManagedRuntime
    runtime.managed_runtime = ManagedRuntime(runtime)
    runtime.native_chat = NativeChat.build(runtime, managed=runtime.managed_runtime)
    if extension_registry is not None:
        # A switch, or a status change into or out of ``ready``, restarts the open sessions whose extensions in effect changed.
        # Changes recorded while the service starts are held until Chat has started (``Runtime.lifetime``).
        from qorqut.native_chat.extension_restart import ExtensionRestarts
        runtime.extension_restarts = ExtensionRestarts(
            runtime.native_chat, extension_registry, held=True,
            start=lambda work: runtime.native_chat.session_work.later("extension-restart", work))
        from qorqut.extension_operations import register as register_extension_operations
        register_extension_operations(registry, extension_registry, runtime.extension_restarts, runtime=runtime)
        # Ordubashy's asks to install, update or remove a downloaded extension, held for the owner's approval.
        from qorqut.domains.extension_tools import ExtensionTools
        runtime.extension_tools = ExtensionTools(runtime, extension_registry).register()
    # The terminal backend is installed later by service composition and read late, so it
    # is not needed here. The switch reads everything late too; the service recovers an interrupted one once all of it exists.
    from qorqut.native_chat.runtime_switch import RuntimeSwitch
    runtime.runtime_switch = RuntimeSwitch(runtime, spawn=runtime.native_chat.session_work.spawner("runtime-switch"))
    from qorqut.overseer.operations import OverseerOperations
    runtime.overseer = OverseerOperations(runtime).register()
    from qorqut.native_chat.nudges import NudgeBackend, delivery_view, isolated, paced
    # The shared reminder service is registered (its operations, legacy wrappers, delivery adapter and runtime.reminders /
    # application.reminders) before the nudge pass can call its reconcile; it needs only the application and inbox; owner delivery uses a selected extension.
    from qorqut.reminders.service import ReminderService
    ReminderService(runtime).register()
    # Snooze expiry runs in the nudge pass's own write unit over the Task service's routing ports and this database: it
    # emits one durable event per due generation and responsibility, changes no Task, acknowledges nothing and starts no
    # agent. Without a Task service there are no snoozes to reconcile.
    tasks = getattr(domains, "tasks", None)
    from qorqut.overseer.due import reconcile as reconcile_due
    # A private Signoff comment kept its event even when no coordinator was
    # available. Readdress only its delivery before the existing nudge reads.
    private_signoff_deliveries = paced(30.0, lambda uow: runtime.private_conversations.reconcile_signoff_deliveries(
        uow, runtime.resolver.runtime_context))

    def reconcile_inbox(uow):
        # The one bounded inbox reconcile hook: the retained Task snoozes, the shared reminders' due boundaries and pending
        # deliveries, then the durable due-extraction membership and its ordinary inbox event in this same host transaction.
        # The reminder pass isolates its own failures with savepoints, so a bad reminder never blocks the rest. Each
        # duty is isolated the same way: one that fails is rolled back and reported alone instead of discarding the
        # others on every pass.
        if tasks:
            isolated(uow, "Task snooze reconcile", lambda: tasks.reconcile_snoozes(uow))
        # Time-critical owner reminders before each calendar event, from the latest background calendar read (never a
        # provider call in this unit); made before the reminder pass so one already due fires in the same pass.
        if runtime.calendar_alerts is not None:
            isolated(uow, "Calendar alerts", lambda: calendar_alerts(uow))
        # A usage limit that was reached or is over: one reminder each to the owner.
        isolated(uow, "Usage limit notices", lambda: usage_limits(uow))
        isolated(uow, "Reminder reconcile", lambda: runtime.reminders.reconcile(uow))
        isolated(uow, "Due extraction reconcile", lambda: reconcile_due(runtime, uow))
        isolated(uow, "Private Signoff delivery reconcile", lambda: private_signoff_deliveries(uow))
        # The Learning Applier's scheduled workflows: queue a run whose time has come, and let a delta proposal follow an
        # approval the Signoff observer missed. Starting a run is the native Chat backend's pass (``experience/runs.py``).
        isolated(uow, "Experience runs due", lambda: runtime.experience.runs.due(uow))
        # The Watcher's hourly runs: queue the run the hour makes due. Starting it is the native Chat backend's pass
        # (``watcher/runs.py``).
        isolated(uow, "Watcher runs due", lambda: runtime.watcher.runs.due(uow))
        # Workflow runs: give a waiting run in an agent's current conversation to its agent.
        # Database work only; schedule firing belongs to ``schedule_engine`` and engine calls to the backend pass (``workflow_runs/runs.py``).
        isolated(uow, "Workflow runs given", lambda: runtime.workflow_runs.due(uow))
        isolated(uow, "Delta proposal decisions", lambda: settle_proposals(uow))
        isolated(uow, "Retire rule check cards", lambda: retire_checks(uow))
        # The daily Action digest: once a local day is over (00:15 in the installation's time zone), its recorded Actions
        # become one Context input that the Context queue files with one model run; a missed day is caught up here.
        isolated(uow, "Context action digest", lambda: action_digests(uow))

    action_digests = paced(60.0, composed.action_digests.run)
    calendar_alerts = paced(20.0, lambda uow: runtime.calendar_alerts.apply(uow))
    usage_limits = paced(5.0, lambda uow: runtime.native_chat.usage_limits.apply(uow))
    settle_proposals = paced(60.0, lambda uow: runtime.experience.settle(uow))
    retire_checks = once(lambda uow: runtime.experience.retire_checks(uow))
    runtime.inbox_nudges = NudgeBackend.build(runtime, inbox, reconcile=reconcile_inbox)
    from qorqut.agentic.inbox import attach_agentic_inbox
    attach_agentic_inbox(runtime, agentic_layer, inbox)
    inbox.delivery = lambda agent_id: delivery_view(runtime.inbox_nudges, agent_id)
    from qorqut.calendar.operations import CalendarOperations
    runtime.calendar = CalendarOperations(
        runtime, providers=selection.calendar_providers, connections=selection.calendar_connections,
        sends_invitations=selection.calendar_sends_invitations).register()
    from qorqut.calendar.alerts import CalendarAlerts
    runtime.calendar_alerts = CalendarAlerts(runtime)

    from .local import LocalFiles
    from qorqut.inbox.focus import FocusService
    runtime.focus = FocusService(inbox, signoffs).register()
    from qorqut.native_chat.user_input import UserInput
    UserInput(runtime).register()
    # Retained Signoff domains are management routing, the Focus attention board and Chat's tab reads (the open tabs a
    # browser-action request names). Selected connectors supply their own private visibility and outcome callbacks through
    # the explicit extension declarations.
    signoff_domains.bind(management=management, focus_board=runtime.focus.board, user_input=runtime.user_input).require()
    from qorqut.inbox.private_conversations import PrivateConversations
    runtime.private_conversations = PrivateConversations(inbox, references=signoffs.notes).register()
    # The owner's own messages across every agent's chat and the private threads, for the owner and the coordinator.
    from qorqut.domains.owner_inputs import OwnerInputs
    owner_inputs = OwnerInputs(runtime).register()
    from qorqut.inbox.resolve import InboxResolve
    InboxResolve(inbox, signoffs, owner_inputs).register()
    from qorqut.inbox.owed_notice import OwedNotice
    from qorqut.inbox.pending_replies import PendingReplies
    runtime.pending_replies = PendingReplies()
    runtime.owed_notice = OwedNotice(runtime)
    # The owner's Settings page as two tools for the coordinator: the same reads and changes as the owner's own routes.
    from qorqut.domains.settings_tools import SettingsTools
    SettingsTools(runtime).register()
    # The timelines of Tasks, Projects and Global: any agent reads one it may read; only the coordinator files.
    from qorqut.domains.timeline import Timeline
    Timeline(runtime).register()
    # The owner's dashboard reads of them: one item's timeline and every open question.
    from qorqut.domains.timeline_owner import TimelineOwner
    TimelineOwner(runtime).register()
    from qorqut.domains.timeline_delivery import TimelineDelivery
    runtime.timeline_delivery = resolver.timeline_delivery = TimelineDelivery(runtime)
    # Its companion: what the records say was done over the same period.
    from qorqut.domains.work_review import WorkReview
    WorkReview(runtime).register()
    # Every agent's own compaction: the handoff it files before its conversation is closed, and what the next one starts with.
    from qorqut.domains.compaction_handoff import CompactionHandoff
    CompactionHandoff(runtime).register()
    # What asks for that handoff when the context fills, then closes the conversation and opens the next one. It runs on the
    # native Chat backend's pass and does nothing unless QORQUT_OWN_COMPACTION is set.
    from qorqut.native_chat.compaction import CompactionController
    runtime.compaction = CompactionController(runtime, spawn=runtime.native_chat.session_work.spawner("compaction-replace"))
    # The Trace's indexing step (``trace/indexer.py``): the transcripts of every agent, then the records, on the same pass; it
    # derives events into its own file.
    from qorqut.trace.indexer import TraceIndexer
    runtime.trace = TraceIndexer(runtime)
    # The Learning Applier's two scheduled workflows (the daily experience extraction and the weekly review and application):
    # their tools, the queue of runs, and the delta proposals that follow the owner's choice on their approval requests.
    from qorqut.experience.operations import Experience
    signoff_domains.observe(Experience(runtime).register().signoff_updated)
    # The Watcher's hourly runs (``watcher/runs.py``) and the one report it may send (``watcher/operations.py``).
    from qorqut.watcher.operations import Watcher
    Watcher(runtime).register()
    # The Trace, the one ordered record of what every agent saw and did: the Learning Applier's four read tools over it.
    from qorqut.trace.tools import Trace
    Trace(runtime).register()

    # Runs of saved workflows by agents, asked for by the owner or Ordubashy or made by a schedule, in the agent's own
    # conversation or a fresh one. Its fresh runs go through the driver the experience runs use, so it follows them.
    from qorqut.workflow_runs.operations import register as register_workflow_runs
    register_workflow_runs(runtime)
    from qorqut.sessions.service import register as register_sessions
    register_sessions(runtime)
    from qorqut.schedules.engine import ScheduleEngine
    runtime.schedule_engine = ScheduleEngine(runtime, changes=changes)
    # The six Project record operations: one existing Project's inventory, item reads and explicit cross-scope links.
    from qorqut.domains.projects import ProjectRecords
    runtime.projects = ProjectRecords(application, domains.items).register(registry)
    # Subprojects: place a Project under another Project, or back at the top level, with its folder.
    from qorqut.domains.projects.move import ProjectMove
    runtime.project_move = ProjectMove(application, paths).register(registry)
    # Move to project: three operations over the engine's task relocation, plus the host adapter for private conversations,
    # Focus cards and unsupported bindings. The adapter is attached here, before the registry freezes.
    from qorqut.domains.tasks.moves import TaskMoves
    runtime.task_moves = TaskMoves(application, domains.tasks).register(registry)
    # Move tables to project: the preview and the atomic relocation of whole Tables (rows, history, CRM memberships, discussion).
    # Move notes to project, and the uploaded file a moved table was imported from: files go to the destination's folder.
    from qorqut.composition.locations import document_root
    from qorqut.domains.documents.moves import NoteMoves
    from qorqut.domains.tables.moves import TableMoves
    from qorqut_operations.documents.relocation import DocumentRelocation
    document_moves = DocumentRelocation(lambda project, path: document_root(paths, project, path))
    runtime.table_moves = TableMoves(application, documents=document_moves).register(registry)
    runtime.note_moves = NoteMoves(application, document_moves).register(registry)
    # The aggregate CRM activity read: the Domain's local activity merged with the directly linked sources, which are read
    # through the composed Task, Signoff, Action and document readers. It owns no storage and writes nothing.
    from qorqut.domains.crm import CRMActivityOperations
    runtime.crm_activity = CRMActivityOperations(application, domains.crm, domains.tasks, domains.items, signoffs).register(registry)
    from qorqut.workspaces import WorkspaceService
    from qorqut.extension_workspaces import HostWorkspaceTypes
    # The pane's workspace types: the ones selected extensions declare in code (today only Focus) and, from the installed
    # contract extensions, one record-list tab per manifest that declares a ``workspace`` while it is ready and on.
    runtime.workspaces = WorkspaceService(application, types=selection.workspace_types(),
        hosted=HostWorkspaceTypes(extension_registry) if extension_registry is not None else None).register(registry)
    from qorqut.owner_bootstrap import OwnerSessionBootstrap
    runtime.owner_bootstrap = OwnerSessionBootstrap(domains.documents, paths).register(registry)
    from qorqut.agents.activity import AgentActivity
    runtime.activity = AgentActivity(runtime).register()
    resolver.activity = runtime.activity
    from qorqut.agents.checkpoints import AgentCheckpoints
    runtime.checkpoints = AgentCheckpoints(runtime)
    from qorqut.agents.attention import register_attention
    attention = register_attention(runtime)
    archive = getattr(runtime.domains, 'archive', None)
    if archive is not None:
        # Archiving a project takes its Tasks off every Todo board in the same write.
        archive.release_todos = attention.release_project
    # Closing a Task takes it off every Todo board and Focus and cancels agents' follow-up reminders, in the same write.
    from qorqut.domains.tasks.closure import TaskClosure
    runtime.domains.tasks.on_change = TaskClosure(attention, runtime.focus.board, runtime.reminders)
    # The one-time alignment of older records with their Tasks needs both boards.
    runtime.domains.records_health.bind(attention, runtime.focus.board)
    from qorqut.agents.attention_delivery import attach_attention_runtime
    attach_attention_runtime(runtime)
    runtime.focus.desktop_url = lambda: next((pair['value'] for pair in LocalFiles(runtime).environment_pairs(None)
        if pair['key'] == 'DESKTOP_CONTROL_URL'), None)
    from .environment import register_environment
    register_environment(runtime)
    from .environment_write import register_environment_write
    register_environment_write(runtime)
    from qorqut.background.integration import register_operations
    register_operations(runtime, job_programs, authority)
    from qorqut.agents.diagnostics import AgentDiagnostics
    AgentDiagnostics(runtime).register()
    # The selected extensions are installed once, on the open registry, before any caller freezes it or serves traffic.
    # Today's extensions fail the start as they always did; a contract extension's code part is installed apart
    # (``install_code``): a fault in it leaves Qorqbot running and the extension needing attention, with nothing of it
    # registered. Its tools are declared only then, so ``builtin_registry`` above has today's selection only.
    contract = extension_registry.loaded if extension_registry is not None else frozenset()
    for extension in selection.extensions:
        if extension.id not in contract:
            extension.install(runtime)
    if extension_registry is not None:
        # The paid-lookup door exists before any code part is installed, so a provider's install can offer it.
        from qorqut.extension_lookups import PaidLookups
        runtime.paid_lookups = PaidLookups(extension_registry)
        # The contact-times door likewise; Qorqbot's own calendars are one of its sources.
        from functools import partial
        from qorqut.calendar import contacts as calendar_contacts
        from qorqut.extension_contacts import CALENDAR, ContactTimes
        runtime.contact_times = ContactTimes(extension_registry).provide(
            CALENDAR, partial(calendar_contacts.read, runtime.calendar))
        from qorqut.extension_record_fields import RecordFields
        runtime.record_fields = RecordFields(runtime)
        from qorqut.extension_registry import NEEDS_FAILED, NOT_LOADED, failed_dependents, install_code
        install_code(runtime, extension_registry, registry)
        # A tool that was renamed answers to its old name where an old name is stored (a Signoff plan, a queued job, a call
        # from a session that still lists it). Only a tool that is installed is given one, and none is ever listed.
        retired_operations.apply_to(registry)
        # Set-ups run through one place, for the owner's card and Ordubashy's tool alike. A loaded contract extension's
        # services are gated by its status and the agents it is in effect for; nothing of it starts before that.
        from qorqut.extension_setup import ExtensionSetups, GatedService
        runtime.extension_setups = ExtensionSetups(extension_registry, extension_registry.setup_handler)
        # Every loaded code part has an entry, empty for one refused, so its own services never run. Its services join
        # only when the lifetime can still be arranged with them (their names and anchors fit the steps that will really
        # run); otherwise the extension needs attention and Qorqbot starts without it.
        from qorqut.extensions import ServiceDeclaration
        runtime.extension_gates = dict.fromkeys(contract, ())

        def refuse_service(ext_id, finding):
            extension_registry.refuse_code(ext_id, finding)
            runtime.extension_gates[ext_id] = ()
            for dependent, provider in failed_dependents(extension_registry.found, {ext_id}).items():
                if dependent not in extension_registry._unloaded:
                    extension_registry.refuse_code(dependent, NEEDS_FAILED.format(provider))
                    runtime.extension_gates[dependent] = ()

        state = runtime.lifetime_state      # the check builds the lifetime early; its shared state is made at start
        arranged = False
        if extension_registry.code:         # with no code part loaded the lifetime is not built here at all
            try:
                runtime.lifetime()
                arranged = True
            except Exception:  # noqa: BLE001 - today's extensions fail the start as they always did
                pass
        for ext_id, item in list(extension_registry.code.items()):
            if ext_id not in extension_registry.code:
                continue
            try:
                declared = tuple(item.extension.services())
                if not all(isinstance(declaration, ServiceDeclaration) for declaration in declared):
                    raise TypeError("not a service declaration")
            except Exception as fault:  # noqa: BLE001 - only the kind of fault is said
                refuse_service(ext_id, NOT_LOADED.format(type(fault).__name__))
                continue
            if arranged and declared:
                runtime.extension_gates[ext_id] = tuple(_Declared(declaration) for declaration in declared)
                try:
                    runtime.lifetime()
                except Exception:  # noqa: BLE001 - a name or an anchor that does not fit
                    runtime.extension_gates[ext_id] = ()
                    refuse_service(ext_id, SERVICES_DO_NOT_FIT)
                    continue
            runtime.extension_gates[ext_id] = tuple(
                GatedService(ext_id, declaration, extension_registry, changes=changes) for declaration in declared)
        runtime.lifetime_state = state
    runtime.recovery_quiescer.required = (*RECOVERY_REQUIRED, *runtime.extension_writers())
    return runtime
