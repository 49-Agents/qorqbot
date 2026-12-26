import argparse
import functools
from importlib import import_module
import importlib.util
import json
import logging
import os
from pathlib import Path
import sys
import threading

from qorqut.background.providers import BackgroundModelClient, ProviderConfig
from qorqut.managed_runtime import mode as runtime_mode
from qorqut.transport.auth import Authentication
from qorqut.transport.compatibility import DashboardCompatibility
from qorqut.transport.managed_launch import ManagedLaunch
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.contracts import DomainError
from . import no_room, restart
from .instance_arguments import add_instance_arguments, instance_paths_from_arguments
from .local import LocalFiles
from .runtime import build_runtime
from .web import create_app

logger = logging.getLogger(__name__)
_DEFAULT_MAINTENANCE = object()

# Module prefix, its factory constants, old files that need the carry-over by themselves, its constant with the failure line.
CONVERTED = (
    ("treg", ("TREG_FACTORY",), ("config/treg-key",), "TREG_CARRY_FAILED"),
    ("openrouter", ("OPENROUTER_FACTORY",), ("config/openrouter-key",), "OPENROUTER_CARRY_FAILED"),
    ("slack", ("SLACK_FACTORY",), ("private/slack/connection.json",), "SLACK_CARRY_FAILED"),
    ("whatsapp", ("WHATSAPP_FACTORY",), ("config/whatsapp-personal.json", "private/whatsapp-personal-send.key",
                                         "private/whatsapp-setup.json", "private/whatsapp"), "WHATSAPP_CARRY_FAILED"),
    ("telegram", ("TELEGRAM_FACTORY",), (), "TELEGRAM_CARRY_FAILED"),
    ("google", ("GOOGLE_FACTORY", "GOOGLE_CALENDAR_FACTORY"), (), "GOOGLE_CARRY_FAILED"),
    ("mail", (), ("private/mail-engine",), "MAIL_CARRY_FAILED"),
    ("fastmail", ("FASTMAIL_FACTORY",), (), "FASTMAIL_CARRY_FAILED"),
)


def _refused(message):
    return DomainError("invalid_configuration", message)


def background_model_factory(local_files, defaults=None, *, client_factory=None):
    client_factory = client_factory or BackgroundModelClient
    defaults = dict(defaults or {})

    def resolve(project_id):
        pairs = local_files.environment_pairs(project_id) if project_id else ()
        own = {pair["key"]: pair["value"] for pair in pairs}
        return client_factory(ProviderConfig.from_environment({**defaults, **local_files.environment(), **own}))
    return resolve


def transcript_capture_configuration(value=None):
    if value is None:
        text = os.environ.get("QORQUT_CAPTURE_TRANSCRIPTS", os.environ.get("BAZARLYK_CAPTURE_TRANSCRIPTS", "true"))
        value = {"true": True, "false": False}.get(text.strip().lower())
    if type(value) is not bool:
        raise _refused("QORQUT_CAPTURE_TRANSCRIPTS must be true or false")
    return value


class TerminalBroker:
    """Loaded at its first use. While it has no tmux, each use looks for one again."""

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
    spec = importlib.util.spec_from_file_location("qorqut_dashboard_pty_broker", component(paths, "dashboard") / "pty_broker.py")
    module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def compose_terminals(runtime, *, paths, endpoint, local, shell, broker, capture_transcripts, terminal_workspace, execution_provider):
    from qorqut.transport.agent_terminal_control import AgentTerminalBackend
    from qorqut.transport.terminals import TerminalService
    runtime.terminals = TerminalService(
        runtime, broker or TerminalBroker(paths), service_url=endpoint, shell=shell, environment=local.environment,
        global_environment=local.environment, agent_environment=local.agent_environment, capture_transcripts=capture_transcripts,
        workspace=terminal_workspace, execution_provider=execution_provider)
    runtime.terminal_backend = AgentTerminalBackend(runtime.terminals)
    return runtime.terminals


def recover_switch(runtime):
    switch = getattr(runtime, "runtime_switch", None)
    if switch is not None:
        try:
            switch.recover()
        except Exception:
            logger.exception("Recovering an interrupted switch of how agents run failed")


def assemble(workspace, *, paths, origins, endpoint, bootstrap_token="", shell="/bin/bash",
             model_client_factory=None, broker=None, database=None, signing_key=None,
             nightly_maintenance=_DEFAULT_MAINTENANCE, capture_transcripts=None, terminal_workspace=None,
             execution_provider=None, recovery_config=None,
             context=None, extensions=None, make_tables=False):
    from qorqut.background.backups import BackupDownloader
    from qorqut.background.integration import attach_background
    from qorqut.browser.access import BrowserAccess
    from qorqut.expert_agents.service import build as build_expert_agents
    from qorqut.inbox.broadcasts import BroadcastDispatcher
    from qorqut.installation import component, installation_config
    from qorqut.managed_runtime.clients import show_thinking_summaries
    from qorqut.managed_runtime.state import state_root
    from qorqut.oncall.service import build as build_oncall
    from qorqut.storage.host_writers import HostTerminalWriters, ManagedHostWriters, ModeHostWriters
    from qorqut.terminal_support import find_tmux
    from qorqut_context.integration.reading import PublishedContextText
    from qorqut_operations.background.programs import ProgramRegistry
    from qorqut_operations.storage.quiescence import KnownZeroWriters

    capture_transcripts = transcript_capture_configuration(capture_transcripts)
    show_thinking_summaries()  # refuses a mistyped setting now
    programs = ProgramRegistry()
    runtime = build_runtime(workspace, paths=paths, database=database, job_programs=programs, context=context,
                            extensions=extensions, make_tables=make_tables)
    runtime.service_origins = tuple(origins)
    runtime.expert_agents = build_expert_agents(runtime, endpoint=endpoint)
    runtime.oncall = build_oncall(runtime, endpoint=endpoint)
    if nightly_maintenance is _DEFAULT_MAINTENANCE:
        from qorqut.storage import backup_place
        from qorqut.storage.versioning import NightlyMaintenance
        folder, check_place = backup_place.for_nightly(runtime.paths)
        nightly_maintenance = NightlyMaintenance(runtime.database, runtime.paths, locks=runtime.locks, extensions=runtime.selection,
                                                 backup_destination=folder, check_place=check_place, git_enabled=True)
    local = LocalFiles(runtime)
    published = PublishedContextText(runtime.domains.shared_context)
    # Agents get the text without counts, which a growing graph would change at every resume.
    runtime.resolver.context_home = published.stable_home_text
    runtime.owner_bootstrap.context_home, runtime.owner_bootstrap.context_status = published.home_text, published.status
    runtime.browser_access = BrowserAccess(runtime)
    runtime.recovery_quiescer.browser_writers = KnownZeroWriters("browser")
    runtime.recovery_quiescer.host_writers = ModeHostWriters(
        ManagedHostWriters(lambda: state_root(runtime.paths)), HostTerminalWriters(find_tmux), runtime.paths)
    terminals = compose_terminals(runtime, paths=paths, endpoint=endpoint, local=local, shell=shell, broker=broker,
                                  capture_transcripts=capture_transcripts, terminal_workspace=terminal_workspace,
                                  execution_provider=execution_provider)
    runtime.managed_launch = ManagedLaunch(
        runtime, service_url=endpoint, environment=local.environment, global_environment=local.environment,
        agent_environment=local.agent_environment, capture_transcripts=capture_transcripts)
    runtime.broadcast_dispatcher = BroadcastDispatcher(runtime, runtime.broadcasts, runtime.managed_launch)
    installation = installation_config()
    if installation is not None:
        from qorqut.bootstrap.handoff_worker import AgentWorker
        runtime.agent_worker = AgentWorker(installation)
    if model_client_factory is None:
        settings = ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "QORQUT_BACKGROUND_MODEL")
        model_client_factory = background_model_factory(local, {key: os.environ[key] for key in settings if key in os.environ})
    attach_background(runtime, programs, model_client_factory=model_client_factory, transcript_source=local.iter_transcripts,
                      maintenance=nightly_maintenance, backup_downloader=BackupDownloader(local.environment))
    if nightly_maintenance is not None:
        runtime.maintenance_capture = nightly_maintenance.bind_runtime(runtime)
    if recovery_config is not None:
        from qorqut.storage.recovery_admin import RecoveryAdminConfig, RecoveryAdministration
        runtime.recovery_admin = RecoveryAdministration(
            runtime.database, RecoveryAdminConfig.load(recovery_config, paths=paths), lambda: runtime.recovery_quiescence(timeout=60),
            extensions=runtime.selection, background_worker=runtime.background)
    recover_switch(runtime)
    compatibility = DashboardCompatibility(runtime, terminals=terminals, background=runtime.background, local_files=local)
    authentication = Authentication(runtime.database, runtime.paths, bootstrap_token=bootstrap_token, signing_key=signing_key,
                                    integration_adapter=runtime.selection.integration_adapter)
    runtime.freeze_registry()
    return create_app(runtime, dashboard_root=component(paths, "dashboard"), authentication=authentication, origins=origins,
                      compatibility=compatibility, terminals=terminals)


def refused_start(error, code):
    if not no_room.stopped_by_disk(error):
        return code
    logger.error(no_room.TEXT)
    return no_room.EXIT_NO_ROOM


def terminals_selected(args) -> bool:
    try:
        return runtime_mode.is_terminal(instance_paths_from_arguments(args, required=("app", "dashboard")))
    except (DomainError, OSError, ValueError):
        return False


def terminal_shell():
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
    import uvicorn
    from qorqut.transport.http import STOPPING

    class Server(uvicorn.Server):
        """Tells event streams, which never end by themselves, to finish before the drain."""

        def handle_exit(self, sig, frame):
            STOPPING.set()
            super().handle_exit(sig, frame)

        def stop(self):
            STOPPING.set()
            self.should_exit = True
    return Server


def carry_over_converted(paths, extensions_config):
    from qorqut.installation import extensions_configuration
    selection_file = paths.instance_root / "config/extensions.json"
    if extensions_config is not None and extensions_config.resolve() != selection_file.resolve():
        return
    try:
        entries = extensions_configuration(selection_file).get("extensions")
    except DomainError:
        entries = None
    selected = {entry.get("factory") for entry in entries if isinstance(entry, dict)} if isinstance(entries, list) else set()
    for name, factories, old_files, failed in CONVERTED:
        module = import_module(f"qorqut.bootstrap.{name}_carry_over")
        if (any(getattr(module, factory) in selected for factory in factories)
                or any(os.path.lexists(paths.instance_root / old) for old in old_files)):
            try:
                module.carry_over(paths.instance_root)
            except Exception:
                print(getattr(module, failed), file=sys.stderr)


def _parser():
    parser = argparse.ArgumentParser(description=instruction_text("main-shared-qorqut-dashboard-and-http-mcp-service"))
    option, environment = parser.add_argument, os.environ.get
    option("--workspace", type=Path, default=None)
    add_instance_arguments(parser)
    option("--project", action="append", default=[])
    option("--host", default=environment("QORQUT_DASH_HOST", "127.0.0.1"))
    option("--port", type=int, default=int(environment("QORQUT_DASH_PORT", "1049")))
    option("--origin", action="append", default=[])
    option("--service-url", default=environment("QORQUT_MCP_URL", environment("BAZARLYK_MCP_URL")))
    option("--token", default=environment("QORQUT_DASH_TOKEN", ""))
    option("--token-file", type=Path, help="Private (0600) file holding the owner bootstrap token, instead of --token")
    option("--extensions-config", type=Path, help="JSON file of the trusted extension selection "
           "({\"extensions\": [...]}); without it the process's own installation configuration decides")
    option("--prepare-agent", nargs=2, metavar=("PROJECT_SLUG", "AGENT"))
    option("--claude-version")
    option("--codex-version")
    option("--recovery-config", type=Path, help="Private external host configuration for local encrypted recovery")
    option("--context-config", type=Path, help="Explicit JSON file of Context RunnerConfig fields (model, effort, limits); "
           "the library defaults apply without it")
    option("--terminal-workspace", type=Path, default=None, help=argparse.SUPPRESS)  # older start commands pass it
    return parser


def _owner_token(args):
    if args.token_file is None:
        return args.token
    from qorqut.private_files import read_private_file
    if args.token:
        raise _refused("Give the owner token once: --token-file replaces --token and QORQUT_DASH_TOKEN")
    token = read_private_file(args.token_file, max_bytes=512).decode().strip()
    if not token:
        raise _refused("The token file is empty")
    return token


def _prepare_agent(app, args):
    from qorqut.transport.auth import AuthenticatedPrincipal
    runtime = app.state.runtime
    slug, selector = args.prepare_agent
    with runtime.owned_preparation():
        with runtime.database.read() as uow:
            actor = app.state.authentication.installation_owner(connection=uow.connection)[0]
        context, _ = app.state.http_api.context(AuthenticatedPrincipal(actor), slug)
        profile, _ = runtime.managed_launch.agent(context, selector)
        versions = {"claude-code": args.claude_version or "", "codex": args.codex_version or ""}
        result = runtime.managed_launch.prepare(profile.agent_id, versions=versions if any(versions.values()) else None)
        print(json.dumps(result, sort_keys=True))


def main(argv=None):
    args = _parser().parse_args(argv)
    if args.terminal_workspace is not None and not terminals_selected(args):
        logger.warning("Ignoring --terminal-workspace: it has no effect while agents run as managed sessions. "
                       "Remove it from this start command.")
    try:
        if args.workspace is None:
            raise _refused("Set the explicit engine workspace with --workspace")
        paths = instance_paths_from_arguments(args, required=("app", "dashboard"))
        from qorqut.bootstrap.extension_change import apply_pending
        from qorqut.bootstrap.extension_install import require_complete
        from qorqut.extensions import installed_selection
        from qorqut.installation import extensions_configuration
        require_complete(paths)
        carry_over_converted(paths, args.extensions_config)

        @functools.cache
        def selection():
            chosen = args.extensions_config
            return installed_selection() if chosen is None else installed_selection(extensions_configuration(chosen))
        apply_pending(paths, selection)
        selection()
        token = _owner_token(args)
        host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
        if ":" in host:
            host = f"[{host.strip('[]')}]"
        address = f"http://{host}:{args.port}"
        listed = filter(None, os.environ.get("QORQUT_SERVICE_ORIGINS", "").split(","))
        context = None
        if args.context_config is not None:
            from qorqut.shared_context.service import runner_config_from_file
            from qorqut_context.integration.service import ContextSettings
            context = ContextSettings(config=runner_config_from_file(args.context_config))
        app = assemble(args.workspace, paths=paths, origins=[*args.origin, *listed, address, f"http://localhost:{args.port}"],
                       endpoint=args.service_url or address + "/mcp", bootstrap_token=token, shell=terminal_shell(), database=None,
                       terminal_workspace=args.terminal_workspace or os.environ.get("QORQUT_TERMINAL_WORKSPACE") or None,
                       recovery_config=args.recovery_config, context=context, extensions=selection(),
                       make_tables=not args.prepare_agent)
        runtime = app.state.runtime
        if args.project:
            with runtime.database.read() as uow:
                registered = {Path(row["workspace"]).resolve() for row in uow.repository("projects").list()}
            if not registered.issuperset(Path(path).expanduser().resolve() for path in args.project):
                runtime.stop()
                raise _refused("--project accepts registered project folders only; it does not import them")
        if args.prepare_agent:
            _prepare_agent(app, args)
            return 0
        server = server_class()(server_config(app, args.host, args.port))
        restart.attach(server)
        server.run()
        if not server.started:
            return refused_start(getattr(app.state, "start_error", None), 3)
        return restart.EXIT_RESTART if restart.requested() else 0
    except (DomainError, OSError, ValueError) as exc:
        logger.error("Service configuration rejected: %s", exc)
        return refused_start(exc, 1)
