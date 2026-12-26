from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from importlib import import_module
import logging
from pathlib import Path
import threading
import time
from types import MappingProxyType, SimpleNamespace

from qorqut import retired_operations, spend_approval
from qorqut.agents.operations import AgentOperations
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.catalog.operations import CatalogOperations
from qorqut.catalog.packages import Catalog
from qorqut.catalog.sources import load_sources
from qorqut.composition.assembly import host_assembly, open_database, require_additive_registrations, require_selected_storage
from qorqut.composition.catalog import builtin_registry, install_contribution
from qorqut.composition.files import FileTargetResolver, lock_paths
from qorqut.composition.policy import HOST_POLICY_RULES
from qorqut.composition.review_exceptions import HOST_REVIEW_EXCEPTIONS
from qorqut.composition.transactions import require_change_feed
from qorqut.extension_exports import ExportFolder
from qorqut.extension_private import PrivateFolder
from qorqut.extensions import NO_EXTENSIONS, ExtensionSet, arrange, installed_selection
from qorqut.instance_paths import InstancePaths
from qorqut.signoffs.ports import SignoffDomains, signoff_ports
from qorqut.transport.auth import human_global_capabilities
from qorqut_operations.application.engine import Application
from qorqut_operations.background.authority import BackgroundAuthority
from qorqut_operations.contracts import DomainError
from qorqut_operations.policy import PolicyResolver
from qorqut_operations.signoffs import SignoffService
from qorqut_operations.storage.admission import InstallationRecoveryLock, RecoveryAdmission
from qorqut_operations.storage.executor import PreparedFileExecutor
from qorqut_operations.storage.files import FileApplier
from qorqut_operations.storage.quiescence import BoundedWriter, KnownZeroWriters, RecoveryQuiescer, worker_alive
from . import stopping
from .lifetime import LifetimeState, ServiceLifetime, ServiceStep
from .ownership import InstanceOwnership
from .recovery_settler import RecoverySettler

logger = logging.getLogger(__name__)

# Required by the recovery barrier, with the services of the selected extensions.
RECOVERY_WRITERS = ("native_chat", "inbox_nudges", "activity", "schedule_engine",
                    "broadcast_dispatcher", "changes", "context", "history")
STEP_ATTRIBUTES = {"context": "context_services", "history": "history_observer"}
BACKUP_WAIT_SECONDS = 20
SERVICES_DO_NOT_FIT = ("Its background services could not be added: a name is already taken, or it names a step to run "
                      "before that this Qorqbot does not have.")


def once(call):
    done = False

    def run(uow):
        nonlocal done
        if not done:
            result = call(uow)
            done = True
            return result
    return run


def _not_quiescent(message, **options):
    return DomainError("recovery_not_quiescent", message, **options)


def _misconfigured(message):
    return DomainError("invalid_configuration", message)


def _bounded(kwargs):
    """The barrier refuses any other timeout before it stops anything."""
    timeout = kwargs.get("timeout", 30)
    return type(timeout) is int and 1 <= timeout <= 600


def _time_left(kwargs, began):
    return {**kwargs, "timeout": max(1, int(kwargs.get("timeout", 30) - (time.monotonic() - began)))}


def _instance_paths(runtime):
    if runtime.paths is None:
        raise _misconfigured("This runtime has no instance folder")
    return runtime.paths


def _prepare(runtime, recover_signoffs):
    """Runs at every start. What a composition lacks is neither read nor imported."""
    from qorqut.migration.retire_permanent_workers import finish_moves_at_start
    database = runtime.database
    finish_moves_at_start(database, runtime.paths)
    if runtime.browser_turns:
        with database.transaction(operation="browser.turn.recover") as uow:
            runtime.browser_turns.recover(uow)
    runtime.application.file_executor.recover_at_start(runtime.application)
    recover_signoffs()
    if runtime.agentic_layer is not None:
        try:
            from qorqut.agentic.editor_recovery import recover
            recover(runtime.agentic_layer)
        except Exception:
            logger.exception("Editor recovery failed at startup")
    if runtime.extension_registry is not None:
        _prepare_extensions(runtime)
    if runtime.maintenance_capture is not None:
        with database.transaction(operation="maintenance.register-worker") as uow:
            runtime.authority.register_worker("maintenance.nightly", uow)
    from qorqut.storage.public_ids import backfill
    backfill(database)
    from qorqut.storage.project_folders import ensure_work_folders
    ensure_work_folders(database, runtime.paths)


def _prepare_extensions(runtime):
    runtime.extension_registry.sync(runtime.database, runtime.agentic_layer, root=runtime.paths.installed_extensions)
    if runtime.extension_setups is not None:
        runtime.extension_setups.kept_new()
        for name in ("google", "fastmail"):
            try:
                import_module(f"qorqut.bootstrap.{name}_carry_over").apply_switches(
                    runtime.paths.instance_root, runtime.database, runtime.extension_registry)
            except Exception:  # the next start tries again
                logger.warning(f"{name}_switches_failed")
    with runtime.database.transaction() as uow:
        runtime.extension_tools.register_worker(uow)
    from qorqut.bootstrap.extension_change import finish
    finish(runtime.paths, report=runtime.extension_tools.report)


# Tests call these methods on stand-ins that hold only the parts a method needs, so none may rely on a private member.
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
    locks: object = None
    background: object = None
    programs: object = None
    authority: object = None
    signoff_domains: object = None
    agentic_layer: object = None
    agentic_view: object = None
    extension_registry: object = None
    extension_restarts: object = None
    extension_setups: object = None
    paid_lookups: object = None
    contact_times: object = None
    record_fields: object = None
    extension_gates: object = None  # contract extension id -> its GatedServices
    agentic_inbox_bridge: object = None
    overseer_retention: object = None
    overseer: object = None
    inbox: object = None
    recovery_quiescer: object = None
    browser_access: object = None
    browser_manager: object = None
    browser_turns: object = None
    recovery_admin: object = None
    recovery_settler: object = None
    maintenance_capture: object = None
    focus: object = None
    activity: object = None
    broadcasts: object = None
    broadcast_dispatcher: object = None
    schedule_engine: object = None
    agent_worker: object = None
    terminal_backend: object = None
    managed_launch: object = None
    terminals: object = None
    runtime_switch: object = None
    background_operations: object = None
    checkpoints: object = None
    management: object = None
    private_conversations: object = None
    calendar: object = None
    owner_bootstrap: object = None
    workspaces: object = None
    changes: object = None
    native_chat: object = None
    expert_agents: object = None
    oncall: object = None
    managed_runtime: object = None
    inbox_nudges: object = None
    reminders: object = None
    calendar_alerts: object = None
    selection: ExtensionSet = NO_EXTENSIONS
    extensions: object = MappingProxyType({})
    context_services: object = None
    history: object = None
    history_observer: object = None
    paths: InstancePaths | None = None
    service_origins: tuple = ()  # the dashboard's own first
    running: set = field(default_factory=set, repr=False)
    ownership: object = None
    lifetime_state: object = field(default=None, repr=False)
    recovery_controllers: dict = field(default_factory=dict, repr=False)  # step name -> (service, BoundedWriter)
    recovery_guard: object = field(default_factory=threading.Lock, init=False, repr=False)

    def agent_context(self, principal, *, diagnostic=False, **options):
        resolve = self.resolver.runtime_context if diagnostic else self.resolver.invocation_context
        return resolve(principal, **options)

    def extension_private(self, extension_id):
        return PrivateFolder(_instance_paths(self).instance_root, extension_id)

    def extension_exports(self, extension_id):
        return ExportFolder(_instance_paths(self), extension_id)

    @contextmanager
    def recovery_quiescence(self, *, look_first=False, closed_by="recovery_admin", backup_id=None, **kwargs):
        """Sessions that are being opened are waited for; with ``look_first`` they refuse the window at once."""
        if self.recovery_quiescer is None:
            raise _not_quiescent("Recovery writer barrier is not installed")
        if not self.recovery_guard.acquire(blocking=False):
            raise _not_quiescent("Another recovery window is in progress", retryable=True)
        try:
            if self.ownership is None or not self.ownership.held:
                raise _not_quiescent("Recovery requires this backend to own the instance")
            self.ownership.verify()
            self.sync_recovery_writers()
            self.recovery_quiescer.refuse_replaced()  # before the look for sessions, which can last all night
            kwargs = self.refuse_open_sessions(**kwargs)
            if self.recovery_quiescer.maintenance_gate is not None:
                self.recovery_quiescer.maintenance_gate.window = closed_by, backup_id
            with self.session_starts_held(look_first, kwargs) as kwargs:
                quiescer = self.recovery_quiescer
                generation = quiescer._generation  # the barrier's first step moves it
                try:
                    with quiescer.quiesce(**kwargs) as proof:
                        yield proof
                except DomainError as error:
                    if (quiescer._generation == generation and quiescer.admission.shutting_down
                            and error.code != "database_replaced"):
                        raise DomainError("service_stopping", "Qorqbot is stopping, so the backup did not start.") from error
                    raise
        finally:
            self.recovery_guard.release()

    @contextmanager
    def session_starts_held(self, look_first, kwargs):
        """A session start that outlives the barrier's stop of Chat would leave writes paused, so it is refused here."""
        work = getattr(self.native_chat, "session_work", None)
        if work is None or not _bounded(kwargs):
            yield kwargs
            return
        opening = DomainError("sessions_opening", "An agent session is still being opened, so the backup did not start.",
                              retryable=True)
        began = time.monotonic()
        limit = min(BACKUP_WAIT_SECONDS, kwargs.get("timeout", 30))
        if not look_first:
            work.hold("backup")
        elif not work.hold_if_idle("backup", limit):
            raise opening
        try:
            try:
                work.wait(max(0.0, limit - (time.monotonic() - began)))
            except TimeoutError as error:
                raise opening from error
            yield self.refuse_open_sessions(**_time_left(kwargs, began))
        finally:
            work.release("backup")

    def refuse_open_sessions(self, **kwargs):
        """Returns ``kwargs`` with the time that is left."""
        writers = self.recovery_quiescer.host_writers
        if writers is None or not _bounded(kwargs):
            return kwargs
        began = time.monotonic()
        try:
            writers.inventory_and_freeze(timeout=kwargs.get("timeout", 30))
        except Exception as error:
            kind = (error.details or {}).get("open_session") if isinstance(error, DomainError) else None
            if not kind:
                raise DomainError("session_inventory_unavailable",
                                  "Open agent sessions could not be checked, so the backup did not start.", retryable=True) from error
            session = {"agent": "An agent", "terminal": "A terminal"}[kind]
            raise DomainError("agent_sessions_open", f"{session} session is open, so the backup did not start.", retryable=True) from error
        return _time_left(kwargs, began)

    def sync_recovery_writers(self):
        """A required step without its service gets no writer, so the barrier refuses. Controllers are kept: a later window resumes what a
        failed one stopped."""
        lifetime = self.lifetime()
        writers, mine = self.recovery_quiescer.writers, {*RECOVERY_WRITERS, *self.extension_writers()}
        steps = {step.name: step for step in lifetime.steps}

        def controller(step):
            return BoundedWriter(step.service, step.name, stop=lambda writer, timeout: step.drain(timeout),
                                 running=step.running or worker_alive, start=lambda writer: step.start())

        def absent(name):
            return KnownZeroWriters(name, verify=lambda: getattr(self, STEP_ATTRIBUTES.get(name, name), None) is None)

        for name in mine:
            writers.pop(name, None)
        for step in (steps[name] for name in lifetime.stop_order if name in mine):
            if step.installed:
                service, _ = self.recovery_controllers.get(step.name, (None, None))
                if service is not step.service:
                    self.recovery_controllers[step.name] = step.service, controller(step)
                writers[step.name] = self.recovery_controllers[step.name][1]
            elif step.required:
                self.recovery_controllers.pop(step.name, None)
            else:
                writers[step.name] = absent(step.name)
        return self.recovery_quiescer

    def extension_services(self):
        gates = self.extension_gates or {}
        return tuple(declaration for extension in self.selection.extensions for declaration in (
            [gate.declaration() for gate in gates[extension.id]] if extension.id in gates else extension.services()))

    def extension_writers(self):
        return tuple(declaration.name for declaration in self.extension_services())

    def register_recovery_writers(self, *, host_writers, browser_writers=None):
        if self.recovery_quiescer is None:
            raise _not_quiescent("Recovery writer barrier is not installed")
        if not callable(getattr(host_writers, "inventory_and_freeze", None)):
            raise TypeError("Recovery requires a concrete legacy-host inventory controller")
        if not callable(getattr(browser_writers, "drain", None)):
            raise TypeError("Recovery writers must implement bounded drain, including known-zero inventories")
        self.recovery_quiescer.host_writers, self.recovery_quiescer.browser_writers = host_writers, browser_writers

    def require_authority(self):
        if self.paths is None or self.database.path != self.paths.database:
            raise DomainError("authority_invalid", "The operational database is not the selected instance database")
        with self.database.read() as uow:
            state = uow.repository("maintenance_state").get("service")
            if state and state["state"] != "open":
                raise DomainError("maintenance", "Operational access is paused for maintenance", retryable=True)

    def validate_target(self):
        self.database.open_existing()
        try:
            self.require_authority()
        except DomainError as error:
            from qorqut.storage.maintenance_gate import advice
            if error.code != "maintenance" or not (text := advice(self.paths)):
                raise
            raise DomainError(error.code, "Qorqbot does not start. " + text, retryable=error.retryable) from error

    def freeze_registry(self):
        self.registry.freeze()
        if self.programs is not None:
            self.programs.freeze()
        return self

    def lifetime(self):
        def undo_cut_off_backup():
            from qorqut.storage.maintenance_gate import reopen_after_cut_off
            reopen_after_cut_off(self.paths, self.database, self.ownership)

        def validate():
            self.ownership.verify()
            self.validate_target()
            self.database.enable_wal()  # an offline copy may have left a DELETE journal

        def start_chat(chat):
            chat.start()
            if self.extension_restarts is not None:
                self.extension_restarts.release()

        def start_history(observer):
            from qorqut.operations_history.composition import start
            start(self)

        def begin(service):
            return service.start()

        def timed(service, timeout):
            return service.stop(timeout=timeout)

        def alive(attribute="thread"):
            return lambda service: bool(getattr(service, attribute, None) and getattr(service, attribute).is_alive())

        stop_timed, stop_plain = stopping.void(timed), stopping.void(lambda service, timeout: service.stop())

        def step(name, absent=None, start=begin, stop=stop_timed, **options):
            service = getattr(self, STEP_ATTRIBUTES[name], None) if name in STEP_ATTRIBUTES else getattr(self, name)
            return ServiceStep(name, service, lambda: start(service), stop, absent, **options)

        def extension_step(declaration):
            return ServiceStep(declaration.name, declaration.service, lambda: (declaration.start or begin)(declaration.service),
                               declaration.stop or stop_timed, timeout=declaration.timeout, required=True, running=declaration.running)

        steps = (
            step("native_chat", "no native chat", start_chat,
                 stopping.void(lambda chat, timeout: chat.stop_observer(timeout=timeout)),
                 required=True, running=lambda chat: worker_alive(chat.backend), timeout=20),
            step("expert_agents", "expert agents are not composed", running=alive()),
            step("oncall", "On-call is not composed", running=alive()),
            step("inbox_nudges", "no inbox nudges", required=True),
            step("activity", "no agent activity", stop=stop_plain, required=True),
            step("signoffs", required=True, recovery="engine"),
            step("background", "background service is not attached", recovery="engine", running=lambda service: service.is_running()),
            step("context", "the shared Context services are not composed", stop=stopping.context_loop(timed),
                 required=True, running=lambda service: bool(service.running)),
            step("agent_worker", "no host worker: this is not a server installation", timeout=15, recovery="caller", running=alive()),
            step("schedule_engine", "no schedule engine", required=True, running=alive()),
            step("broadcast_dispatcher", "no broadcast dispatcher", running=alive()),
            # Anchors for extension services.
            ServiceStep("sandbox", None, absent="project sandbox is not installed"),
            ServiceStep("previews", None, absent="private previews are not installed"),
            step("recovery_admin", "no private recovery configuration", recovery="caller"),
            step("changes", "no change feed", lambda feed: feed.start_external_writer_ticker(self.database.dedicated_connection),
                 stop_plain, required=True, running=alive("_ticker_thread")),
            step("history", "operational history is not composed", start_history,
                 stopping.history_observer(lambda observer, timeout: observer.stop(timeout)),
                 required=True, running=lambda observer: observer.state().started and not observer.state().stopping),
            step("recovery_settler", "no recovery settler", timeout=15, recovery="caller"),
            step("maintenance_capture", "nightly capture is not bound", stop=stopping.capture_service(timed),
                 recovery="caller", running=lambda service: bool(service.running)))
        stop_order = ("recovery_admin", "maintenance_capture", "recovery_settler", "agent_worker", "context", "history", "inbox_nudges",
                      "expert_agents", "oncall", "native_chat", "schedule_engine", "broadcast_dispatcher", "activity", "changes",
                      "previews", "sandbox", "background", "signoffs")
        steps, stop_order = arrange(steps, stop_order, self.extension_services(), extension_step)
        if self.lifetime_state is None:
            self.lifetime_state = LifetimeState(ownership=self.ownership, running=self.running)
        return ServiceLifetime(self.database, self.application.writer_admission, validate,
                               (partial(_prepare, self, self.signoffs.recover_at_start),), steps, stop_order,
                               self.lifetime_state, before=undo_cut_off_backup)

    def start(self):
        self.lifetime().start()
        return self

    def own_instance(self):
        self.lifetime().own()
        return self

    def release_instance(self):
        self.lifetime().release()

    @contextmanager
    def owned_preparation(self):
        self.own_instance()
        try:
            yield self
        finally:
            self.release_instance()

    def stop(self):
        return self.lifetime().stop()


def build_runtime(workspace, *, paths, database=None, worker_profiles=None,
                  job_consequence_verifier=None, global_capabilities_provider=human_global_capabilities,
                  job_programs=None, register_domains=None, context=None, extensions=None, extension_code=True,
                  make_tables=False):
    """``workspace`` is the absolute base of the protected configuration. A ``database`` must have been opened for exactly this
    selection. ``make_tables`` is for the service's own start; without it an extension with tables of its own sits this run out."""
    from qorqut_operations.background.programs import ProgramRegistry
    from qorqut import extension_index, extension_registry
    from qorqut.bootstrap.extension_install import require_complete
    from qorqut.composition.extension_tables import recorded

    if not isinstance(paths, InstancePaths):
        raise _misconfigured("Assembly requires the explicit instance paths")
    require_complete(paths)
    if not Path(workspace).is_absolute():
        raise _misconfigured("The protected configuration workspace must be an absolute path")
    workspace = Path(workspace).resolve()
    configured = selection = installed_selection() if extensions is None else extensions
    if not isinstance(selection, ExtensionSet):
        raise _misconfigured("Extensions are the owner's startup selection")
    release = {"app_version": extension_registry.app_version(), "platform": extension_registry.current_platform()}
    found = extension_registry.discover(paths, selected=selection.ids, **release, shipped=lambda: (
        extension_registry.contract.skill_names_of(load_sources(workspace, paths=paths))))
    loaded = {}
    if make_tables and database is not None:
        raise _misconfigured("Tables are made only before the store is opened here")
    if extension_code:
        found, selection, loaded = extension_registry.load_code(found, selection, recorded=recorded(paths.database))
    if make_tables:
        from qorqut.bootstrap.extension_tables import make
        refused = dict(make(paths, selection, loaded))
    else:
        refused = {ext_id: extension_registry.TABLES_AT_NEXT_START for ext_id, item in loaded.items() if item.tables is not None}

    def unload(findings):
        nonlocal found, selection, loaded
        for ext_id, finding in findings.items():
            found, selection, loaded = extension_registry.unload(found, selection, loaded, ext_id, finding)
    unload(refused)
    unload({ext_id: extension_registry.NEEDS_FAILED.format(provider)
            for ext_id, provider in extension_registry.failed_dependents(found, set(refused)).items()})
    from qorqut.agentic.installation import RecoveryPendingError, open_installation
    try:
        agentic_layer, agentic_view = open_installation(paths, configured.ids)
    except DomainError as error:
        pending = isinstance(error, RecoveryPendingError)
        if make_tables and (pending or getattr(error.__cause__, "code", None) == "lock_timeout"):
            # The recovery command that a pending error names needs the lock file; after a timeout, a held instance is the better answer.
            try:
                InstanceOwnership(paths).acquire().release()
            except DomainError as refusal:
                if refusal.code == "instance_in_use" and not pending:
                    raise
        raise
    if database is None:
        from .changes import ChangeFeed
        database = open_database(paths, host_assembly(ChangeFeed(), selection, tables=recorded(paths.database)))
    elif database.path != paths.database:
        raise _misconfigured("The database is not the selected instance database")
    else:
        database = database.open_existing()
        require_selected_storage(database.assembly, selection, tables=recorded(paths.database))
    installed = extension_registry.ExtensionRegistry(
        found, changes=require_change_feed(database.assembly.change_publisher), code=loaded,
        offered=extension_index.offered(extension_index.app_index(paths), found, **release))
    if selection:
        selection.bind_readiness(installed.contributes)
    return compose_runtime(
        workspace, paths=paths, database=database, selection=selection, agentic_layer=agentic_layer, agentic_view=agentic_view,
        registry=builtin_registry(configured), worker_profiles=worker_profiles, job_consequence_verifier=job_consequence_verifier,
        global_capabilities_provider=global_capabilities_provider, register_domains=register_domains, context=context,
        job_programs=ProgramRegistry() if job_programs is None else job_programs, extension_registry=installed)


def compose_runtime(workspace, *, paths, database, selection, agentic_layer, agentic_view, registry, worker_profiles=None,
                    job_consequence_verifier=None, global_capabilities_provider=human_global_capabilities,
                    job_programs, register_domains=None, context=None, extension_registry=None):
    """Inert. The order is the order of registration; lambdas read what is installed later."""
    from qorqut.dashboard_preferences import apply_operational_timezone
    apply_operational_timezone(paths.runtime)  # before an import reads the clock
    from qorqut import attention_queue, extension_workspaces, management, owner_bootstrap, owner_work, workspaces
    from qorqut.agentic.access import AgenticAccess
    from qorqut.agentic.inbox import attach_agentic_inbox
    from qorqut.agents import activity, attention, attention_delivery, checkpoints, diagnostics
    from qorqut.background.integration import register_operations
    from qorqut.bootstrap.email_guidance import validate_package
    from qorqut.browser import access, agent_browsers, operations as browser_operations, turns
    from qorqut.calendar import alerts, operations as calendar_operations
    from qorqut.composition.locations import document_root
    from qorqut.domains import (compaction_handoff, crm, owner_inputs, projects, settings_tools, timeline, timeline_delivery,
                                timeline_owner, work_review)
    from qorqut.domains.documents.moves import NoteMoves
    from qorqut.domains.projects.move import ProjectMove
    from qorqut.domains.tables.moves import TableMoves
    from qorqut.domains.tasks import closure, moves as task_moves
    from qorqut.experience.operations import Experience
    from qorqut.expert_agents.messages import ExpertMessages
    from qorqut.inbox import broadcasts, focus, owed_notice, pending_replies, private_conversations, resolve, service
    from qorqut.managed_runtime.manager import ManagedRuntime
    from qorqut.native_chat import chat, compaction, nudges, runtime_switch, user_input
    from qorqut.operations_history.composition import bind as bind_history
    from qorqut.overseer import due, operations as overseer_operations, retention
    from qorqut.reminders.service import ReminderService
    from qorqut.schedules.engine import ScheduleEngine
    from qorqut.sessions.service import register as register_sessions
    from qorqut.shared_context.service import ContextServices, compose_context
    from qorqut.storage.maintenance_gate import RecordedGate
    from qorqut.trace import indexer, tools
    from qorqut.watcher.operations import Watcher
    from qorqut.workflow_runs.operations import register as register_workflow_runs
    from qorqut_operations.documents.relocation import DocumentRelocation
    from .environment import register_environment
    from .environment_write import RESOURCE, file_target, register_environment_write
    from .local import LocalFiles, desktop_url

    workspace = Path(workspace).resolve()
    validators = {"email-management": validate_package}
    require_additive_registrations(database.assembly, selection, validators)
    changes = require_change_feed(database.assembly.change_publisher)
    attention_queue.watch(changes, selection)
    owner_work.watch(changes)
    attention.watch(changes, selection)
    locks = lock_paths(paths)
    catalog = Catalog(database, paths.runtime, registry)
    resolver = AgentConfigResolver(database, paths, registry, catalog=catalog, native_connections=selection.native_connections,
                                   plugin_handlers={**validators, **selection.package_validators})
    resolver.agentic_view, resolver.extensions = agentic_view, extension_registry
    if agentic_view is not None:
        agentic_view.extensions = extension_registry
        if extension_registry is not None:
            extension_registry.view = agentic_view
    AgenticAccess(resolver, agentic_view).register(registry)
    if global_capabilities_provider is human_global_capabilities:
        global_capabilities_provider = partial(human_global_capabilities, additional=selection.global_capabilities)
    policy = PolicyResolver(registry, resolver, rules=HOST_POLICY_RULES, worker_profiles=worker_profiles,
                            job_consequence_verifier=job_consequence_verifier, human_global_capabilities=global_capabilities_provider)
    recovery_lock = InstallationRecoveryLock(locks.recovery)
    admission = RecoveryAdmission(installation_lock=recovery_lock, serving=False)
    authority = BackgroundAuthority(database, job_programs)
    file_targets = FileTargetResolver(lambda resource: domains.resolve_file_target(resource))
    file_targets.register(RESOURCE, lambda resource: file_target(runtime, resource))
    file_targets.register("artifact_files", lambda resource: publisher.resolve_file_target(resource))
    file_targets.register("agent_bootstrap_files", lambda resource: agents.resolve_file_target(resource))
    file_applier = FileApplier(database, file_targets.seal(), locks=locks)
    signoff_domains = SignoffDomains()
    signoffs = SignoffService(database, signoff_ports(
        signoff_domains, private_signoffs=retired_operations.with_retired_names(selection.private_signoffs),
        outcomes=retired_operations.with_retired_names(selection.signoff_outcomes)), locks=locks, file_applier=file_applier)
    application = Application(database, registry, policy=policy, signoffs=signoffs, context_resolver=policy.refresh_context,
                              writer_admission=admission, review_exceptions=HOST_REVIEW_EXCEPTIONS)
    signoffs.bind(application)
    application.file_executor = PreparedFileExecutor(database, file_applier, writer_admission=admission)
    install_contribution(registry, signoffs.contribution())
    spend_approval.register(application.registry)
    agents = AgentOperations(resolver)
    agents.register(registry, application, extension_capabilities=selection.global_capabilities)
    publisher = CatalogOperations(catalog, sources=load_sources(workspace, paths=paths))
    publisher.register(registry, application)
    composed = compose_context(application, paths, context)
    if register_domains is None:
        from qorqut.domains import register_project_domains as register_domains
    domains = register_domains(registry, application, paths, catalog=catalog, agent_resolver=resolver, job_programs=job_programs,
                               filing=composed.filing, graph_edits=composed.graph_edits, queue=composed.queue,
                               on_revision=composed.on_revision, extensions=selection)
    tasks = getattr(domains, "tasks", None)
    if extension_registry is not None and tasks is not None:
        from qorqut.extension_records import HostRecordTypes
        tasks.record_types = HostRecordTypes(extension_registry)
    inbox = service.InboxService(application, domains, resolver=resolver, sources=selection.sources).register()
    resolver.management = management.ManagementService(application, inbox=inbox).register()
    runtime = Runtime(
        database, paths.operations, workspace, registry, resolver, policy, application, agents, catalog, publisher, domains,
        file_applier, signoffs, inbox=inbox, management=resolver.management, agentic_layer=agentic_layer, agentic_view=agentic_view,
        extension_registry=extension_registry, programs=job_programs, authority=authority, signoff_domains=signoff_domains,
        paths=paths, locks=locks, browser_turns=turns.BrowserTurnQueue(), ownership=InstanceOwnership(paths),
        recovery_quiescer=RecoveryQuiescer(
            database, admission=admission, signoffs=BoundedWriter(signoffs, "signoffs"), installation_lock=recovery_lock,
            background=KnownZeroWriters("background", verify=lambda: runtime.background is None),
            maintenance_gate=RecordedGate(database, paths), required=RECOVERY_WRITERS),
        selection=selection, extensions=selection.instances())
    ExpertMessages(runtime).register()
    runtime.recovery_settler = RecoverySettler(runtime.recovery_quiescer)
    runtime.browser_access = access.BrowserAccess(runtime)
    browser_operations.register_browser_operation(runtime)
    browser_operations.register_agent_browser_management(runtime)
    runtime.browser_manager = agent_browsers.AgentBrowserManager(runtime)
    runtime.changes = changes
    bind_history(runtime)
    runtime.context_services = ContextServices(composed, database, paths, programs=job_programs, reader=domains.shared_context,
                                               changes=changes)
    runtime.broadcasts = broadcasts.Broadcasts(inbox).register()
    runtime.overseer_retention = retention.Retention(runtime)
    runtime.managed_runtime = ManagedRuntime(runtime)
    runtime.native_chat = chat.NativeChat.build(runtime, managed=runtime.managed_runtime)
    session_work = runtime.native_chat.session_work
    if extension_registry is not None:
        from qorqut.domains.extension_tools import ExtensionTools
        from qorqut.extension_operations import register as register_extension_operations
        from qorqut.native_chat.extension_restart import ExtensionRestarts
        runtime.extension_restarts = ExtensionRestarts(  # held until Chat has started
            runtime.native_chat, extension_registry, held=True,
            start=lambda work: runtime.native_chat.session_work.later("extension-restart", work))
        register_extension_operations(registry, extension_registry, runtime.extension_restarts, runtime=runtime)
        runtime.extension_tools = ExtensionTools(runtime, extension_registry).register()
    runtime.runtime_switch = runtime_switch.RuntimeSwitch(runtime, spawn=session_work.spawner("runtime-switch"))
    runtime.overseer = overseer_operations.OverseerOperations(runtime).register()
    ReminderService(runtime).register()
    paced, isolated, delivery_view, reconcile_due = nudges.paced, nudges.isolated, nudges.delivery_view, due.reconcile
    calendar_alerts = paced(20.0, lambda uow: runtime.calendar_alerts.apply(uow))
    duties = (
        ("Usage limit notices", paced(5.0, lambda uow: runtime.native_chat.usage_limits.apply(uow))),
        ("Reminder reconcile", lambda uow: runtime.reminders.reconcile(uow)),
        ("Due extraction reconcile", lambda uow: reconcile_due(runtime, uow)),
        ("Private Signoff delivery reconcile", paced(30.0, lambda uow: (
            runtime.private_conversations.reconcile_signoff_deliveries(uow, runtime.resolver.runtime_context)))),
        ("Experience runs due", lambda uow: runtime.experience.runs.due(uow)),
        ("Watcher runs due", lambda uow: runtime.watcher.runs.due(uow)),
        ("Workflow runs given", lambda uow: runtime.workflow_runs.due(uow)),
        ("Delta proposal decisions", paced(60.0, lambda uow: runtime.experience.settle(uow))),
        ("Retire rule check cards", once(lambda uow: runtime.experience.retire_checks(uow))),
        ("Context action digest", paced(60.0, composed.action_digests.run)))

    def reconcile_inbox(uow):
        """A duty that fails is rolled back alone."""
        if tasks:
            isolated(uow, "Task snooze reconcile", lambda: tasks.reconcile_snoozes(uow))
        if runtime.calendar_alerts is not None:
            isolated(uow, "Calendar alerts", partial(calendar_alerts, uow))
        for name, duty in duties:
            isolated(uow, name, partial(duty, uow))

    runtime.inbox_nudges = nudges.NudgeBackend.build(runtime, inbox, reconcile=reconcile_inbox)
    attach_agentic_inbox(runtime, agentic_layer, inbox)
    inbox.delivery = lambda agent_id: delivery_view(runtime.inbox_nudges, agent_id)
    runtime.calendar = calendar_operations.CalendarOperations(
        runtime, providers=selection.calendar_providers, connections=selection.calendar_connections,
        sends_invitations=selection.calendar_sends_invitations).register()
    runtime.calendar_alerts = alerts.CalendarAlerts(runtime)
    runtime.focus = focus.FocusService(inbox, signoffs).register()
    user_input.UserInput(runtime).register()
    signoff_domains.bind(management=runtime.management, focus_board=runtime.focus.board, user_input=runtime.user_input).require()
    runtime.private_conversations = private_conversations.PrivateConversations(inbox, references=signoffs.notes).register()
    resolve.InboxResolve(inbox, signoffs, owner_inputs.OwnerInputs(runtime).register()).register()
    runtime.pending_replies = pending_replies.PendingReplies()
    runtime.owed_notice = owed_notice.OwedNotice(runtime)
    for part in (settings_tools.SettingsTools, timeline.Timeline, timeline_owner.TimelineOwner):
        part(runtime).register()
    runtime.timeline_delivery = resolver.timeline_delivery = timeline_delivery.TimelineDelivery(runtime)
    work_review.WorkReview(runtime).register()
    compaction_handoff.CompactionHandoff(runtime).register()
    runtime.compaction = compaction.CompactionController(runtime, spawn=session_work.spawner("compaction-replace"))
    runtime.trace = indexer.TraceIndexer(runtime)
    signoff_domains.observe(Experience(runtime).register().signoff_updated)
    Watcher(runtime).register()
    tools.Trace(runtime).register()
    register_workflow_runs(runtime)
    register_sessions(runtime)
    runtime.schedule_engine = ScheduleEngine(runtime, changes=changes)
    documents = DocumentRelocation(lambda project, path: document_root(paths, project, path))
    runtime.projects = projects.ProjectRecords(application, domains.items).register(registry)
    runtime.project_move = ProjectMove(application, paths).register(registry)
    runtime.task_moves = task_moves.TaskMoves(application, domains.tasks).register(registry)
    runtime.table_moves = TableMoves(application, documents=documents).register(registry)
    runtime.note_moves = NoteMoves(application, documents).register(registry)
    runtime.crm_activity = crm.CRMActivityOperations(application, domains.crm, domains.tasks, domains.items, signoffs).register(registry)
    runtime.workspaces = workspaces.WorkspaceService(
        application, types=selection.workspace_types(),
        hosted=None if extension_registry is None else extension_workspaces.HostWorkspaceTypes(extension_registry)).register(registry)
    runtime.owner_bootstrap = owner_bootstrap.OwnerSessionBootstrap(domains.documents, paths).register(registry)
    runtime.activity = resolver.activity = activity.AgentActivity(runtime).register()
    runtime.checkpoints = checkpoints.AgentCheckpoints(runtime)
    todos = attention.register_attention(runtime)
    if getattr(domains, "archive", None) is not None:
        domains.archive.release_todos = todos.release_project
    domains.tasks.on_change = closure.TaskClosure(todos, runtime.focus.board, runtime.reminders)
    domains.records_health.bind(todos, runtime.focus.board)
    attention_delivery.attach_attention_runtime(runtime)
    runtime.focus.desktop_url = lambda: desktop_url(LocalFiles(runtime))
    register_environment(runtime)
    register_environment_write(runtime)
    register_operations(runtime, job_programs, authority)
    diagnostics.AgentDiagnostics(runtime).register()
    contract = frozenset() if extension_registry is None else extension_registry.loaded
    for extension in selection.extensions:
        if extension.id not in contract:
            extension.install(runtime)
    if extension_registry is not None:
        _install_contract_extensions(runtime, contract)
    runtime.recovery_quiescer.required = (*RECOVERY_WRITERS, *runtime.extension_writers())
    return runtime


def _install_contract_extensions(runtime, contract):
    """A fault becomes the extension's finding; Qorqbot runs without it."""
    from qorqut.calendar import contacts
    from qorqut.extension_contacts import CALENDAR, ContactTimes
    from qorqut.extension_lookups import PaidLookups
    from qorqut.extension_record_fields import RecordFields
    from qorqut.extension_registry import NEEDS_FAILED, NOT_LOADED, failed_dependents, install_code
    from qorqut.extension_setup import ExtensionSetups, GatedService
    from qorqut.extensions import ServiceDeclaration
    installed = runtime.extension_registry
    # Before the code parts, whose install may use these.
    runtime.paid_lookups = PaidLookups(installed)
    runtime.contact_times = ContactTimes(installed).provide(CALENDAR, partial(contacts.read, runtime.calendar))
    runtime.record_fields = RecordFields(runtime)
    install_code(runtime, installed, runtime.registry)
    retired_operations.apply_to(runtime.registry)
    runtime.extension_setups = ExtensionSetups(installed, installed.setup_handler)
    gates = runtime.extension_gates = dict.fromkeys(contract, ())

    def refuse(ext_id, finding):
        gates[ext_id] = ()
        installed.refuse_code(ext_id, finding)
        for dependent, provider in failed_dependents(installed.found, {ext_id}).items():
            if dependent not in installed._unloaded:
                installed.refuse_code(dependent, NEEDS_FAILED.format(provider))
                gates[dependent] = ()

    def arranges():
        try:
            runtime.lifetime()
            return True
        except Exception:
            return False

    state = runtime.lifetime_state  # ``arranges`` makes one
    arranged = bool(installed.code) and arranges()
    for ext_id, item in list(installed.code.items()):
        if ext_id not in installed.code:
            continue
        try:
            declared = tuple(item.extension.services())
            if not all(isinstance(declaration, ServiceDeclaration) for declaration in declared):
                raise TypeError("not a service declaration")
        except Exception as fault:
            refuse(ext_id, NOT_LOADED.format(type(fault).__name__))
            continue
        if arranged and declared:
            gates[ext_id] = tuple(SimpleNamespace(declaration=lambda declaration=declaration: declaration) for declaration in declared)
            if not arranges():
                refuse(ext_id, SERVICES_DO_NOT_FIT)
                continue
        gates[ext_id] = tuple(GatedService(ext_id, declaration, installed, changes=runtime.changes) for declaration in declared)
    runtime.lifetime_state = state
