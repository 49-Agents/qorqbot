import base64
from contextlib import nullcontext
from dataclasses import dataclass
import os
from pathlib import Path
import time

import anyio
from starlette.responses import JSONResponse

from qorqut import agent_cli_launch
from qorqut.agents.global_scope import active_global
from qorqut.bootstrap.preparation import prepare_agent
from qorqut.composition.locations import agent_workspace
from qorqut.managed_runtime import mode
from qorqut.management.identity import require_protected_control
from qorqut_operations.contracts import DomainError, Principal
from qorqut_operations.project_lifecycle import owner_may_act

from .http import NO_STORE, STOPPING, checked_fields, event_stream, read_json, same_origin
from .managed_launch import ManagedLaunch
from .mcp import in_worker

RECHECK_SECONDS = 5


@dataclass(frozen=True)
class TerminalExecution:
    """Where one project's terminals run. ``endpoint`` is the service as seen from there."""

    broker: object
    endpoint: str
    interpreter: str | None
    version_provider: object
    environment_resolver: object
    # Stable for one container generation; without it two selections are compared by all their fields.
    target_identity: object | None = None
    # None keeps the preparation's own check, which looks on the host.
    interpreter_validator: object | None = None


def _same_execution(bound, selected):
    if bound.target_identity is None and selected.target_identity is None:
        return bound == selected
    return bound.target_identity == selected.target_identity


def _unavailable(message):
    return DomainError("operation_unavailable", message)


def _event(name):
    return f"event: {name}\ndata: {{}}\n\n".encode()


def _data(output):
    return b"data: " + base64.b64encode(output) + b"\n\n"


class _WorkspaceShell:
    """The owner's plain shell number ``slot`` (1-3) in the workspace: no agent, so no ``row``."""

    row = None

    def __init__(self, service, context, slot):
        self.service, self.context, self.slot, self.broker = service, context, slot, service.broker

    def check(self):
        self.service.owner(self.context)

    def moved(self):
        return False

    def binding(self):
        return self.service.workspace_binding(self.context, self.slot)

    def open(self, reconnect=False, **size):
        return self.service.open_workspace(self.context, slot=self.slot, **size)


class _AgentTerminal:
    """An agent's terminal, authorized, with the execution every step of the request then shares."""

    def __init__(self, service, context, project, selector):
        self.service, self.context, self.project, self.selector = service, context, project, selector
        self.profile, self.row = self.check()
        self.execution = service.execution(project)
        self.broker = self.execution.broker

    def check(self):
        return self.service.agent(self.context, self.selector)

    def moved(self):
        """Whether the project's terminals now run elsewhere."""
        return (self.service.execution_provider is not None
                and not _same_execution(self.execution, self.service.execution(self.project)))

    def binding(self):
        return self.service.binding(self.row, self.broker)

    def open(self, **options):
        terminal, _, self.row = self.service.open(self.context, self.project, self.selector, execution=self.execution,
                                                  **options)
        return terminal


class TerminalService(ManagedLaunch):
    def __init__(self, runtime, broker, *, service_url, shell="/bin/bash", environment=None, version_provider=None,
                 preparation=prepare_agent, capture_transcripts=True, global_environment=None, agent_environment=None,
                 workspace=None, execution_provider=None):
        if Path(shell).name not in ("bash", "sh", "dash", "zsh", "fish"):
            raise ValueError("Terminals start an interactive shell only")
        super().__init__(runtime, service_url=service_url, environment=environment, version_provider=version_provider,
                         preparation=preparation, capture_transcripts=capture_transcripts,
                         global_environment=global_environment, agent_environment=agent_environment)
        self.broker, self.execution_provider, self.shell = broker, execution_provider, [shell, "-i"]
        self.workspace = Path(runtime.workspace if workspace is None else workspace)

    def require_terminals(self):
        """Runs before anything touches tmux or the broker."""
        paths = getattr(self.runtime, "paths", None)
        if mode.switching(paths):
            raise DomainError("runtime_switching", "Agents are being switched. Try again in a minute.", retryable=True)
        if not mode.is_terminal(paths):
            raise DomainError("terminal_mode_off", "Agents run as managed sessions on this installation.")

    def execution(self, project):
        provided = self.execution_provider(project) if project is not None and self.execution_provider else None
        if provided is None:
            return TerminalExecution(self.broker, self.service_url, None, self.version_provider, self._environment)
        if isinstance(provided, TerminalExecution) and provided.broker is not None:
            return provided
        raise _unavailable("The project terminal execution backend is invalid")

    def owner(self, context):
        """Refuses everybody but the installation owner, here in Global or in an active project."""
        self.runtime.require_authority()
        with self.runtime.database.read() as uow:
            caller = self.runtime.application.current_context(context, uow)
            person, project_id = caller.principal_kind == "human", caller.project_id
            if project_id is not None:
                if not person or not owner_may_act(uow.connection, caller.principal_id, project_id):
                    raise DomainError("forbidden", "Terminal access requires the installation owner in an active project")
                return
            installation = uow.repository("installation").get("service")
            if not person or not installation or installation["owner_principal_id"] != caller.principal_id:
                raise DomainError("forbidden", "Global terminals require the installation owner")

    def agent(self, context, selector):
        """``(profile, indexed)`` of the active agent with this id or name; agents are found in Global only."""
        self.owner(context)
        with self.runtime.database.read() as uow:
            found = context.project_id is None and uow.connection.execute(
                "SELECT * FROM agent_profiles WHERE (agent_id=? OR name=?) AND status='active'",
                (selector, selector)).fetchone()
            if not found:
                raise DomainError("not_found", "Registered active agent was not found in this workspace")
            caller = self.runtime.application.current_context(context, uow)
            require_protected_control(uow, caller.principal_id, caller.principal_kind, [found["agent_id"]])
            return self._profile(found["agent_id"], uow)

    def binding(self, row, broker=None):
        """``(key, session, folder)``. The underscore, never in an agent's name, keeps ids and names apart."""
        agent_id = row["agent_id"]
        session = (self.broker if broker is None else broker).session_name("global", "_" + agent_id)
        return f"{self.runtime.root}\0global\0{agent_id}", session, str(agent_workspace(self.runtime.paths, agent_id))

    def workspace_binding(self, context, slot=1):
        self.owner(context)
        folder = self.workspace.expanduser().resolve()
        if not folder.is_dir():
            raise DomainError("invalid_configuration", "The Qorqut workspace is unavailable")
        suffix = "" if slot == 1 else f"-{slot}"
        return (f"{folder}\0workspace-terminal{suffix}", self.broker.session_name("global", "workspace" + suffix),
                str(folder))

    @staticmethod
    def size(body):
        cols, rows = body.get("cols", 120), body.get("rows", 32)
        if not type(cols) is type(rows) is int or not 20 <= cols <= 500 or not 5 <= rows <= 250:
            raise DomainError("validation_error", "Terminal dimensions must be 20-500 columns and 5-250 rows")
        return cols, rows

    def _admitted(self):
        admission = self.runtime.application.writer_admission
        return nullcontext() if admission is None else admission.writer()

    def open(self, context, project, selector, *, cols=120, rows=32, execution=None, reconnect=False):
        """``(terminal, profile, row)``. ``reconnect`` attaches to a live session without preparing the agent again."""
        self.require_terminals()
        with self._admitted():
            profile, row = self.agent(context, selector)
            execution = execution or self.execution(project)
            broker = execution.broker
            if broker is None or not broker.tmux_available():
                raise _unavailable("Registered agent terminals require the tmux mirror backend")
            key, session, folder = self.binding(row, broker)
            if not reconnect or not broker.session_alive(session):
                self._prepare(execution, profile.agent_id)
                shell, env = self._agent_shell(execution, dict(execution.environment_resolver(profile, project)), folder)
                broker.ensure_session(session, shell, folder, env=env, cols=cols, rows=rows)
            return broker.get_or_start(key, broker.attach_cmd(session), folder, cols=cols, rows=rows), profile, row

    def _prepare(self, execution, agent_id):
        versions = execution.version_provider()
        chosen = {name: value for name in ("interpreter", "interpreter_validator")
                  if (value := getattr(execution, name)) is not None}
        self.preparation(self.runtime.resolver, Principal(agent_id, "agent"), endpoint=execution.endpoint,
                         versions={"claude-code": versions} if isinstance(versions, str) else versions,
                         capture_transcripts=self.capture_transcripts, **chosen)

    def _agent_shell(self, execution, env, folder):
        """``(command, environment)`` with the start files the preparation wrote into the agent's folder."""
        prepared, shell = Path(folder) / ".qorqut", self.shell
        if execution.target_identity is None:
            # The host's CLI may be a copy downloaded since the service started; a container has its own.
            env = agent_cli_launch.session_environment(env)
        else:
            env["QORQUT_REGISTRATION"] = str(prepared / "registration.json")
        name, bash_start, zsh_folder = Path(shell[0]).name, prepared / "agent-shell.bash", prepared / "zsh"
        if name == "bash" and bash_start.is_file():
            shell = [shell[0], "--rcfile", str(bash_start), "-i"]
        elif name == "zsh" and (zsh_folder / ".zshrc").is_file() and "ZDOTDIR" not in env:
            # The prepared files load the owner's own set-up from here first.
            env.update(QORQBOT_USER_ZDOTDIR=os.environ.get("ZDOTDIR", ""), ZDOTDIR=str(zsh_folder))
        return shell, env

    def open_workspace(self, context, *, slot=1, cols=120, rows=32):
        self.require_terminals()
        with self._admitted():
            broker = self.broker
            if broker is None or not broker.tmux_available():
                raise _unavailable("The workspace terminal requires the tmux mirror backend")
            key, session, folder = self.workspace_binding(context, slot)
            # ``plain`` keeps our updater settings out of the owner's own Claude Code.
            env = agent_cli_launch.session_environment(self.global_environment(), plain=True)
            broker.ensure_session(session, self.shell, folder, env=env, cols=cols, rows=rows)
            return broker.get_or_start(key, broker.attach_cmd(session), folder, cols=cols, rows=rows)

    def listing(self, context, project):
        self.owner(context)
        broker = self.execution(project).broker
        if broker is None or not broker.tmux_available():
            return []
        agents = []
        if context.project_id is None:
            with self.runtime.database.read() as uow:
                profiles = uow.connection.execute(
                    "SELECT * FROM agent_profiles WHERE status='active' ORDER BY name").fetchall()
                agents = [row for row in profiles if active_global(uow.connection, row["agent_id"]) is not None]
        live = set(broker.list_sessions(broker.session_prefix(project["slug"] if project else "global")))
        return [{"agent": row["name"], "agent_id": row["agent_id"], "done": False}
                for row in agents if self.binding(row, broker)[1] in live]

    def attachment(self):
        """The service that ties a terminal to the selected native conversation, None without native Chat."""
        native = getattr(self.runtime, "native_chat", None)
        return None if native is None else native.attachment

    def _required_attachment(self):
        service = self.attachment()
        if service is None:
            raise _unavailable("Native conversation attachment is unavailable")
        return service

    def reconnect_selected(self, context, project, selector, execution, revision, *, cols=120, rows=32):
        """Resumes exactly the selected conversation in the agent's terminal; never starts a fresh one."""
        self.require_terminals()
        service = self._required_attachment()
        agent_id = self.agent(context, selector)[1]["agent_id"]
        view = service.state(agent_id)
        if view["mode"] != "selected":
            raise DomainError("selection_required",
                              "No conversation is selected for this agent yet; start the agent in its terminal first")
        if view["selection"]["revision"] != revision:
            raise DomainError("revision_conflict", "The selected conversation changed; reload and try again")
        if view["state"] in ("attached", "reconnecting"):
            return view
        if view["action"] != "reconnect":
            raise DomainError("invalid_transition", view["detail"] or "The terminal cannot be reconnected")
        self.open(context, project, selector, cols=cols, rows=rows, execution=execution)
        return service.reconnect(agent_id, revision)

    async def route(self, request, context, project, tail):
        self.require_terminals()
        method = request.method
        if tail == ["terminals"] and method == "GET":
            return JSONResponse(await in_worker(self.listing, context, project))
        match tail:
            case ["workspace-terminal", action] if project is None:
                target = _WorkspaceShell(self, context, 1)
            case ["workspace-terminal", "2" | "3" as slot, action] if project is None:
                target = _WorkspaceShell(self, context, int(slot))
            case ["terminal", selector, action]:
                target = await in_worker(_AgentTerminal, self, context, project, selector)
                if (method, action) == ("GET", "attachment"):
                    view = await in_worker(self._required_attachment().state, target.row["agent_id"])
                    return JSONResponse({"ok": True, "attachment": view}, headers=NO_STORE)
            case _:
                raise DomainError("not_found", "Terminal endpoint is not registered")
        if (method, action) == ("GET", "stream"):
            return await self._stream(request, target)
        if method != "POST":
            raise DomainError("not_found", "Terminal endpoint is not registered")
        return JSONResponse(**await self._act(request, target, action))

    async def _stream(self, request, target):
        same_origin(request, "Terminal streams must originate in this dashboard")
        # Only a client that claims a conversation is held to it.
        claimed = None if target.row is None else request.query_params.get("attachment")
        conversation = None if claimed is None else self.attachment()

        def check_claim():
            if conversation is not None:
                conversation.check_input(target.row["agent_id"], claimed)

        def ended():
            """The event that ends the stream: the caller, the claim and the place are checked anew."""
            try:
                target.check()
                check_claim()
                return "done" if target.moved() else None
            except DomainError as error:
                detached = conversation is not None and error.code in ("terminal_not_attached", "terminal_changed")
                return "detached" if detached else "done"

        await in_worker(check_claim)
        opened = await in_worker(lambda: target.open(reconnect=True))

        async def events():
            # Its own limiter: an idle stream blocks a thread and must not drain the shared pool.
            terminal, checked, limiter = opened, time.monotonic(), anyio.CapacityLimiter(1)
            output, cursor = terminal.snapshot()
            if output:
                # Lets a client leave the device queries of old output unanswered.
                yield _event("replay")
                yield _data(output)
            while not STOPPING.is_set() and not await request.is_disconnected():
                if time.monotonic() - checked >= RECHECK_SECONDS:
                    end = await in_worker(ended)
                    if end is not None:
                        yield _event(end)
                        return
                    checked = time.monotonic()
                output, cursor = terminal.tail_from(cursor)
                if output:
                    yield _data(output)
                if terminal.done:
                    key, session, folder = target.binding()
                    broker = target.broker
                    if not broker.session_alive(session):
                        yield _event("done")
                        return
                    terminal = broker.get_or_start(key, broker.attach_cmd(session), folder, cols=terminal.cols,
                                                   rows=terminal.rows)
                    cursor = 0
                if not output:
                    wait = getattr(terminal, "wait_output", None)
                    if wait is None:
                        await anyio.sleep(0.03)
                    else:
                        await anyio.to_thread.run_sync(wait, cursor, 0.25, limiter=limiter)
        return event_stream(events())

    async def _act(self, request, target, action):
        """The arguments of the JSON response to one POST."""
        body = await read_json(request, limit=128 * 1024)
        size, agent = {"cols", "rows"}, target.row is not None
        fields = {"start": size, "resize": size, "input": {"data", "mode", "attachment"}, "stop": ()}
        if agent:
            fields["attach"] = size | {"revision"}
        if action not in fields:
            raise DomainError("not_found", "Terminal action is not registered")
        checked_fields(body, fields[action])
        broker = target.broker
        if not agent:
            await in_worker(target.check)
        if broker is None:
            raise _unavailable("Terminal backend is unavailable")
        key, session, folder = target.binding()
        if action == "attach":
            if body.get("revision") is None:
                raise DomainError("validation_error", "revision is required")
            cols, rows = self.size(body)
            view = await in_worker(lambda: self.reconnect_selected(
                target.context, target.project, target.selector, target.execution, body["revision"], cols=cols, rows=rows))
            return {"content": {"ok": True, "attachment": view}, "headers": NO_STORE}
        if action == "start":
            cols, rows = self.size(body)
            terminal = await in_worker(lambda: target.open(cols=cols, rows=rows))
            label = {"agent": target.profile.data["name"]} if agent else {"workspace": folder}
            return {"content": {"ok": True, **label, "cols": terminal.cols, "rows": terminal.rows, "done": False}}
        # The agent's lock keeps a stop out of a guarded input and of a reconnect.
        conversation = self.attachment() if agent and (action == "stop" or body.get("mode") == "selected") else None
        if action == "stop":
            def stop():
                with nullcontext() if conversation is None else conversation.locks(target.row["agent_id"]):
                    killed = False
                    try:
                        killed = broker.kill_session(session)
                    finally:
                        stopped = broker.stop(key)
                    return bool(stopped or killed)
            return {"content": {"ok": await in_worker(stop)}}
        terminal = broker.get(key)
        if terminal is None:
            raise DomainError("not_found", "No live terminal mirror is attached")
        if action == "resize":
            cols, rows = self.size(body)
            terminal.resize(rows, cols)
            await in_worker(broker.resize_session, session, rows, cols)
        else:
            text = body.get("data")
            if not isinstance(text, str) or len(text) > 65536:
                raise DomainError("validation_error", "Terminal input requires bounded text")
            if body.get("mode", "terminal") not in ("terminal", "selected", "diagnostic"):
                raise DomainError("validation_error", "Unknown terminal input mode")

            def write():
                terminal.write(text.encode("utf-8"))
            if conversation is None:
                write()
            else:
                await in_worker(conversation.guarded, target.row["agent_id"], body.get("attachment"), write)
        return {"content": {"ok": True}}
