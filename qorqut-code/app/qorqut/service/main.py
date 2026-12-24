"""Explicit service assembly. Importing this module never launches work."""

from qorqut_agentic.behavior.tool_help import text as instruction_text

import argparse
import functools
import importlib.util
import json
import logging
import os
from pathlib import Path
import sys
import threading

from qorqut.background.providers import BackgroundModelClient, ProviderConfig
from qorqut_operations.contracts import DomainError
from qorqut.transport.auth import Authentication
from qorqut.transport.compatibility import DashboardCompatibility
from qorqut.transport.managed_launch import ManagedLaunch
from qorqut.managed_runtime import mode as runtime_mode
from .local import LocalFiles
from .instance_arguments import add_instance_arguments, instance_paths_from_arguments
from .runtime import build_runtime
from .web import create_app

_DEFAULT_MAINTENANCE = object()


def background_model_factory(local_files, defaults=None, *, client_factory=None):
    """Compose project model clients from the trusted defaults, Global settings and the project's own overrides."""
    defaults = dict(defaults or {})
    client_factory = BackgroundModelClient if client_factory is None else client_factory

    def resolve(project_id):
        trusted = {**defaults, **local_files.environment()}
        own = {row["key"]: row["value"] for row in local_files.environment_pairs(project_id)} if project_id else {}
        return client_factory(ProviderConfig.from_environment({**trusted, **own}))
    return resolve


def transcript_capture_configuration(value=None):
    if value is None:
        value = os.environ.get("QORQUT_CAPTURE_TRANSCRIPTS", os.environ.get("BAZARLYK_CAPTURE_TRANSCRIPTS", "true")).strip().lower()
        if value in {"true", "false"}:
            value = value == "true"
    if type(value) is not bool:
        raise DomainError("invalid_configuration", "QORQUT_CAPTURE_TRANSCRIPTS must be true or false")
    return value


class TerminalBroker:
    """The dashboard's tmux broker (``pty_broker.py``), loaded the first time a terminal is used.

    Composing the service in managed mode, or on a computer without tmux, must not load it, start a process or write a file; the
    module binds the tmux program it finds when it is loaded, so a tmux installed while the service runs is looked for again
    each time a call finds none."""

    def __init__(self, paths, load=None):
        self._paths, self._load, self._module, self._lock = paths, load, None, threading.Lock()

    def module(self):
        with self._lock:
            if self._module is None:
                try:
                    self._module = (self._load or load_terminal_broker)(self._paths)
                except (OSError, ImportError, AttributeError) as error:
                    raise DomainError("operation_unavailable", "Agent terminals are not available on this installation") from error
            if getattr(self._module, "TMUX", True) is None:
                from qorqut.terminal_support import find_tmux
                self._module.TMUX = find_tmux()
            return self._module

    def __getattr__(self, name):
        if name.startswith("__") or name in {"_paths", "_load", "_module", "_lock"}:
            raise AttributeError(name)
        return getattr(self.module(), name)


def load_terminal_broker(paths):
    from qorqut.installation import component
    path = component(paths, 'dashboard') / 'pty_broker.py'
    spec = importlib.util.spec_from_file_location("qorqut_dashboard_pty_broker", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def compose_terminals(runtime, *, paths, endpoint, local, shell, broker, capture_transcripts, terminal_workspace, execution_provider):
    """The terminal side of the service, composed in every mode as at DUAL: it starts no process, writes no file and needs no
    tmux. Whether it may be used is decided at call time by the installation's mode (``TerminalService.require_terminals``)."""
    from qorqut.transport.agent_terminal_control import AgentTerminalBackend
    from qorqut.transport.terminals import TerminalService
    terminals = TerminalService(runtime, broker or TerminalBroker(paths), service_url=endpoint, shell=shell,
        environment=local.environment, global_environment=local.environment, agent_environment=local.agent_environment,
        capture_transcripts=capture_transcripts, workspace=terminal_workspace, execution_provider=execution_provider)
    # The native binding adapter reaches terminals through the backend.
    runtime.terminals = terminals
    runtime.terminal_backend = AgentTerminalBackend(terminals)
    return terminals


def recover_switch(runtime):
    """At start, after the managed runtime and the terminal side exist. A failure here is logged and never stops the service."""
    switch = getattr(runtime, "runtime_switch", None)
    if switch is None:
        return
    try:
        switch.recover()
    except Exception:  # noqa: BLE001 - recovery of an interrupted switch must not keep the service from starting
        logging.getLogger(__name__).exception("Recovering an interrupted switch of how agents run failed")


def assemble(workspace, *, paths, origins, endpoint, bootstrap_token="", shell="/bin/bash",
             model_client_factory=None, broker=None, database=None, signing_key=None,
             nightly_maintenance=_DEFAULT_MAINTENANCE, capture_transcripts=None, terminal_workspace=None,
             execution_provider=None, recovery_config=None,
             context=None, extensions=None, make_tables=False):
    from qorqut.background.integration import attach_background
    from qorqut_operations.background.programs import ProgramRegistry

    capture_transcripts = transcript_capture_configuration(capture_transcripts)
    from qorqut.managed_runtime.clients import show_thinking_summaries
    show_thinking_summaries()  # a typing mistake in QORQUT_SHOW_THINKING_SUMMARIES stops the start, not every agent's preparation
    programs = ProgramRegistry()
    runtime = build_runtime(workspace, paths=paths, database=database, job_programs=programs, context=context,
                            extensions=extensions, make_tables=make_tables)
    # The service's own origins, in the order it was given them (the dashboard's address is the first). A set-up that has
    # no request of its own reads it here, for a link the owner opens in a browser (``Runtime.service_origins``).
    runtime.service_origins = tuple(origins)
    # The expert sessions beside the agents: their store, their runtime and their owner surface, composed once here
    # (``expert_agents/service.py`` is the one module that imports their parts). Inert until a session opens. Their
    # clients reach the service at the same advertised endpoint the managed sessions are given.
    from qorqut.expert_agents.service import build as build_expert_agents
    runtime.expert_agents = build_expert_agents(runtime, endpoint=endpoint)
    # On-call, the owner's stand-in: active only between its Start and Stop, so composing it starts nothing.
    from qorqut.oncall.service import build as build_oncall
    runtime.oncall = build_oncall(runtime, endpoint=endpoint)
    if nightly_maintenance is _DEFAULT_MAINTENANCE:
        from qorqut.storage import backup_place
        from qorqut.storage.versioning import NightlyMaintenance
        folder, check_place = backup_place.for_nightly(runtime.paths)
        nightly_maintenance = NightlyMaintenance(runtime.database, runtime.paths, locks=runtime.locks, extensions=runtime.selection,
                                                 backup_destination=folder, check_place=check_place, git_enabled=True)
    local = LocalFiles(runtime)
    from qorqut_context.integration.reading import PublishedContextText
    published_context = PublishedContextText(runtime.domains.shared_context)
    # AGENTS.md gets the stable form (no revision, totals or counts): the graph grows between preparations without its
    # text changing, so a resume does not re-send the whole file. The owner bootstrap and diagnostics keep the full text.
    runtime.resolver.context_home = published_context.stable_home_text
    runtime.owner_bootstrap.context_home = published_context.home_text
    runtime.owner_bootstrap.context_status = published_context.status
    from qorqut_operations.storage.quiescence import KnownZeroWriters
    from qorqut.storage.host_writers import ManagedHostWriters
    from qorqut.browser.access import BrowserAccess
    runtime.browser_access = BrowserAccess(runtime)
    # Browser lease mutations participate in shared admission; the browser class has no separate writer service.
    runtime.recovery_quiescer.browser_writers = KnownZeroWriters("browser")
    # A live managed agent host (a headless client session that outlives the service) refuses the window; it never closes or
    # kills one. In Terminals mode the Qorqut tmux socket is read as well; the mode is asked at each window, and managed mode
    # never runs tmux.
    from qorqut.managed_runtime.state import state_root
    from qorqut.storage.host_writers import HostTerminalWriters, ModeHostWriters
    from qorqut.terminal_support import find_tmux
    runtime.recovery_quiescer.host_writers = ModeHostWriters(
        ManagedHostWriters(lambda: state_root(runtime.paths)), HostTerminalWriters(find_tmux), runtime.paths)
    terminals = compose_terminals(runtime, paths=paths, endpoint=endpoint, local=local, shell=shell, broker=broker,
                                  capture_transcripts=capture_transcripts, terminal_workspace=terminal_workspace,
                                  execution_provider=execution_provider)
    launch = ManagedLaunch(runtime, service_url=endpoint,
        environment=local.environment, global_environment=local.environment,
        agent_environment=local.agent_environment, capture_transcripts=capture_transcripts)
    # The managed runtime prepares every session it opens through this service.
    runtime.managed_launch = launch
    from qorqut.inbox.broadcasts import BroadcastDispatcher
    runtime.broadcast_dispatcher = BroadcastDispatcher(runtime, runtime.broadcasts, launch)
    # A server installation (one with an installation configuration) has the host worker inside the service; a folder or desktop
    # installation has none, and its hooks bootstrap synchronously.
    from qorqut.installation import installation_config
    installation = installation_config()
    if installation is not None:
        from qorqut.bootstrap.handoff_worker import AgentWorker
        runtime.agent_worker = AgentWorker(installation)
    if model_client_factory is None:
        service_provider = {key: os.environ[key] for key in ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "QORQUT_BACKGROUND_MODEL") if key in os.environ}
        model_client_factory = background_model_factory(local, service_provider)

    from qorqut.background.backups import BackupDownloader
    attach_background(runtime, programs, model_client_factory=model_client_factory, transcript_source=local.iter_transcripts,
        maintenance=nightly_maintenance,
        backup_downloader=BackupDownloader(local.environment))
    if nightly_maintenance is not None:
        runtime.maintenance_capture = nightly_maintenance.bind_runtime(runtime)
    if recovery_config is not None:
        from qorqut.storage.recovery_admin import RecoveryAdminConfig, RecoveryAdministration
        selected = RecoveryAdminConfig.load(recovery_config, paths=paths)
        runtime.recovery_admin = RecoveryAdministration(runtime.database, selected,
            lambda: runtime.recovery_quiescence(timeout=60), extensions=runtime.selection,
            background_worker=runtime.background)
    # The managed runtime and the terminal side both exist now: finish what a service that died mid-switch left behind.
    recover_switch(runtime)
    compatibility = DashboardCompatibility(runtime, terminals=terminals, background=runtime.background, local_files=local)
    authentication = Authentication(runtime.database, runtime.paths, bootstrap_token=bootstrap_token, signing_key=signing_key,
                                    integration_adapter=runtime.selection.integration_adapter)
    from qorqut.installation import component
    # Trusted registration is complete: nothing can declare or install an operation once traffic is served.
    runtime.freeze_registry()
    return create_app(runtime, dashboard_root=component(paths, 'dashboard'), authentication=authentication, origins=origins,
        compatibility=compatibility, terminals=terminals)


def refused_start(error, code):
    """The exit code of a start that failed with ``error``: ``code``, or the one that says the disk is the reason."""
    from qorqut.service import no_room
    if not no_room.stopped_by_disk(error):
        return code
    logging.getLogger(__name__).error(no_room.TEXT)
    return no_room.EXIT_NO_ROOM


def terminals_selected(args) -> bool:
    """Whether this installation's setting says Terminals right now. Anything that cannot be read is managed."""
    try:
        return runtime_mode.is_terminal(instance_paths_from_arguments(args, required=("app", "dashboard")))
    except (DomainError, OSError, ValueError):
        return False


def terminal_shell():
    """The owner's login shell for terminals, or bash when it is one a terminal does not start."""
    shell = os.environ.get("SHELL", "/bin/bash")
    return shell if Path(shell).name in {"bash", "sh", "dash", "zsh", "fish"} else "/bin/bash"


# Above this many open connections uvicorn answers 503. One dashboard page asks for all its scripts and styles at once,
# and an HTTP/2 front (``tailscale serve``) opens a connection here for each of those requests; every open tab and agent
# also holds event streams. The limit leaves room for that and stays below the usual soft limit of 1024 open files.
CONNECTION_LIMIT = 600


def server_config(app, host, port):
    """The service's ``uvicorn.Config``."""
    import uvicorn
    return uvicorn.Config(app, host=host, port=port, proxy_headers=False, server_header=False, access_log=False,
                          timeout_graceful_shutdown=10, limit_concurrency=CONNECTION_LIMIT, log_level="info")


def server_class():
    """The service's ``uvicorn.Server``: a stop signal first tells open event streams to finish, and ``stop`` is the same
    stop asked for from inside (``service/restart.py``) with no signal recorded, so the process is not ended by a signal
    raised again after serving and ``main`` returns the restart code."""
    import uvicorn
    from qorqut.transport.http import STOPPING

    class Server(uvicorn.Server):
        def handle_exit(self, sig, frame):
            # Open event streams (a dashboard tab) never end by themselves: tell them to finish before the drain starts.
            STOPPING.set()
            super().handle_exit(sig, frame)

        def stop(self):
            STOPPING.set()
            self.should_exit = True
    return Server


# The extensions that came under the extension contract, in the order their carry-overs run: the module of the carry-over,
# the old selection entries it replaces (its factory constants) and the old files that need it with no entry left, and the
# line it names when it fails. Each carry-over is its own module under ``qorqut.bootstrap``.
CONVERTED = (
    ("treg", ("TREG_FACTORY",), ("config/treg-key",), "TREG_CARRY_FAILED"),
    ("openrouter", ("OPENROUTER_FACTORY",), ("config/openrouter-key",), "OPENROUTER_CARRY_FAILED"),
    ("slack", ("SLACK_FACTORY",), ("private/slack/connection.json",), "SLACK_CARRY_FAILED"),
    ("whatsapp", ("WHATSAPP_FACTORY",), ("config/whatsapp-personal.json", "private/whatsapp-personal-send.key",
                                         "private/whatsapp-setup.json", "private/whatsapp"), "WHATSAPP_CARRY_FAILED"),
    # Telegram keeps nothing of its old set-up in the instance: its factory in the selection alone says an installation made
    # before needs the carry-over (``qorqut.bootstrap.telegram_carry_over`` says which old configuration file it reads).
    ("telegram", ("TELEGRAM_FACTORY",), (), "TELEGRAM_CARRY_FAILED"),
    ("google", ("GOOGLE_FACTORY", "GOOGLE_CALENDAR_FACTORY"), (), "GOOGLE_CARRY_FAILED"),
    # The email engine never had a selection entry: its private folder alone says an installation needs the carry-over.
    ("mail", (), ("private/mail-engine",), "MAIL_CARRY_FAILED"),
    ("fastmail", ("FASTMAIL_FACTORY",), (), "FASTMAIL_CARRY_FAILED"),
)


def carry_over_converted(paths, extensions_config):
    """Runs the carry-over of every converted extension whose old entry or old file is still in the instance.

    Only the instance's own selection file counts: a start with another selection file changes nothing. A carry-over
    that fails unexpectedly prints its fixed line and the service starts all the same."""
    selection_file = paths.instance_root / 'config/extensions.json'
    if extensions_config is not None and extensions_config.resolve() != selection_file.resolve():
        return
    from importlib import import_module
    from qorqut.installation import extensions_configuration
    try:
        entries = extensions_configuration(selection_file).get('extensions')
    except DomainError:
        entries = None
    selected = {entry.get('factory') for entry in entries if isinstance(entry, dict)} if isinstance(entries, list) else set()
    for name, factories, old_files, failed in CONVERTED:
        module = import_module(f'qorqut.bootstrap.{name}_carry_over')
        if (selected.intersection(getattr(module, factory) for factory in factories)
                or any(os.path.lexists(paths.instance_root / old) for old in old_files)):
            try:
                module.carry_over(paths.instance_root)
            except Exception:  # The service starts even if an unexpected carry-over error occurs.
                print(getattr(module, failed), file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description=instruction_text('main-shared-qorqut-dashboard-and-http-mcp-service'))
    parser.add_argument("--workspace", type=Path, default=None)
    add_instance_arguments(parser)
    parser.add_argument("--project", action="append", default=[])
    parser.add_argument("--host", default=os.environ.get("QORQUT_DASH_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("QORQUT_DASH_PORT", "1049")))
    parser.add_argument("--origin", action="append", default=[])
    parser.add_argument("--service-url", default=os.environ.get("QORQUT_MCP_URL", os.environ.get("BAZARLYK_MCP_URL")))
    parser.add_argument("--token", default=os.environ.get("QORQUT_DASH_TOKEN", ""))
    parser.add_argument("--token-file", type=Path, help="Private (0600) file holding the owner bootstrap token, instead of --token")
    parser.add_argument("--extensions-config", type=Path, help="JSON file of the trusted extension selection "
                        "({\"extensions\": [...]}); without it the process's own installation configuration decides")
    parser.add_argument("--prepare-agent", nargs=2, metavar=("PROJECT_SLUG", "AGENT"))
    parser.add_argument("--claude-version")
    parser.add_argument("--codex-version")
    parser.add_argument("--recovery-config", type=Path, help="Private external host configuration for local encrypted recovery")
    parser.add_argument("--context-config", type=Path, help="Explicit JSON file of Context RunnerConfig fields (model, effort, limits); "
                        "the library defaults apply without it")
    # The owner's own Workspace shell opens here in Terminals mode. While agents run as managed sessions there are no terminals, so
    # the option has no effect; an earlier version's start command still passes it, and that must not end the service at start.
    parser.add_argument("--terminal-workspace", type=Path, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.terminal_workspace is not None and not terminals_selected(args):
        logging.getLogger(__name__).warning("Ignoring --terminal-workspace: it has no effect while agents run as managed sessions. "
                                            "Remove it from this start command.")
    try:
        if args.workspace is None:
            raise DomainError("invalid_configuration", "Set the explicit engine workspace with --workspace")
        paths = instance_paths_from_arguments(args, required=("app", "dashboard"))
        from qorqut.extensions import installed_selection
        from qorqut.installation import extensions_configuration
        from qorqut.private_files import read_private_file
        # An unfinished install of today's extensions stops the start before anything else is changed.
        from qorqut.bootstrap.extension_install import require_complete
        require_complete(paths)
        # An installation made before an extension came under the extension contract is carried over before the selection is
        # read: the contract folder is refused while its id is still selected, and its files must be where it reads them.
        carry_over_converted(paths, args.extensions_config)
        # A pending extension change (install, update or removal) is applied here, before the selection is read.
        # Its tables are made then, which needs the selection; it is read once, by the first that asks.
        from qorqut.bootstrap.extension_change import apply_pending
        read_selection = functools.cache(lambda: installed_selection() if args.extensions_config is None
                                         else installed_selection(extensions_configuration(args.extensions_config)))
        apply_pending(paths, read_selection)
        # The owner's startup selection of installed extensions is fixed for this process; the store must match it.
        selection = read_selection()
        token = args.token
        if args.token_file is not None:
            if token:
                raise DomainError("invalid_configuration", "Give the owner token once: --token-file replaces --token and QORQUT_DASH_TOKEN")
            token = read_private_file(args.token_file, max_bytes=512).decode().strip()
            if not token:
                raise DomainError("invalid_configuration", "The token file is empty")
        local_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
        if ":" in local_host:
            local_host = "[" + local_host.strip("[]") + "]"
        origins = args.origin + [value for value in os.environ.get("QORQUT_SERVICE_ORIGINS", "").split(",") if value]
        origins += [f"http://{local_host}:{args.port}", f"http://localhost:{args.port}"]
        endpoint = args.service_url or f"http://{local_host}:{args.port}/mcp"
        context_settings = None
        if args.context_config is not None:
            from qorqut_context.integration.service import ContextSettings
            from qorqut.shared_context.service import runner_config_from_file
            context_settings = ContextSettings(config=runner_config_from_file(args.context_config))
        # The store is opened by ``build_runtime``, after it has made the tables of the loaded extensions, with the
        # store's own record of extension tables as part of its composition.
        app = assemble(args.workspace, paths=paths, origins=origins, endpoint=endpoint, bootstrap_token=token,
            shell=terminal_shell(), database=None,
            terminal_workspace=args.terminal_workspace or os.environ.get("QORQUT_TERMINAL_WORKSPACE") or None,
            recovery_config=args.recovery_config, context=context_settings, extensions=selection,
            # Only the service's own start makes tables; a command-line preparation leaves an extension with tables to
            # make unloaded, and the next start makes them.
            make_tables=not args.prepare_agent)
        database = app.state.runtime.database
        if args.project:
            with database.read() as uow:
                registered = {str(Path(row["workspace"]).resolve()) for row in uow.repository("projects").list()}
            if any(str(Path(path).expanduser().resolve()) not in registered for path in args.project):
                app.state.runtime.stop()
                raise DomainError("invalid_configuration", "--project accepts registered project folders only; it does not import them")
        if args.prepare_agent:
            # Preparing an agent writes its bootstrap material, so only the backend that owns the instance may do it:
            # ownership, target validation and mutation admission for the preparation alone, and no service is started.
            with app.state.runtime.owned_preparation():
                runtime, slug, selector = app.state.runtime, *args.prepare_agent
                with database.read() as uow:
                    actor = app.state.authentication.installation_owner(connection=uow.connection)[0]
                from qorqut.transport.auth import AuthenticatedPrincipal
                context, project = app.state.http_api.context(AuthenticatedPrincipal(actor), slug)
                profile, _ = runtime.managed_launch.agent(context, selector)
                versions = ({"claude-code": args.claude_version or "", "codex": args.codex_version or ""}
                            if args.claude_version or args.codex_version else None)
                result = runtime.managed_launch.prepare(profile.agent_id, versions=versions)
                print(json.dumps(result, sort_keys=True))
                return 0
        server = server_class()(server_config(app, args.host, args.port))
        from qorqut.service import restart
        restart.attach(server)
        server.run()
        if not server.started:
            return refused_start(getattr(app.state, "start_error", None), 3)
        return restart.EXIT_RESTART if restart.requested() else 0
    except (DomainError, OSError, ValueError) as exc:
        logging.getLogger(__name__).error("Service configuration rejected: %s", exc)
        return refused_start(exc, 1)
