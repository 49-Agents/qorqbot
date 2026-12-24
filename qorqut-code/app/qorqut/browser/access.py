"""Registered browser access: the agents' configured browser, and Ordubashy's managed Global desktops.

Projects have no browsers. Every target is an agent's configured browser (``configured:<agent>``: the agent's tabs in the
Shared browser) or a managed Global desktop (``desktop:<surface>``). The configured Ordubashy may also select a permanent
worker's tabs by the worker's agent ID, for example to see the page that worker is on."""

from contextlib import contextmanager
import hashlib
import logging
import mimetypes
import re
import base64
import threading
import time
import uuid
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut.composition.locations import agent_workspace_of
from .operations import BROWSER_OPERATION
from .targets import DESKTOP_KEY, DESKTOP_TARGETS, BrowserTargets
from .turns import BrowserTurnQueue

# What a stateless native handle names when it is the caller's own configured browser.
OWN = "own"
# Written or touched by every command for its own bookkeeping; never a result of the command.
_BOOKKEEPING_FILES = frozenset({"command.lock", "agent-browser.json"})

# Several commands in one call. An MCP request lives 60 s on the agent's side: the stdio bridge gives each request one
# RETRY_WINDOW and each HTTP request one HTTP_REQUEST_TIMEOUT, both 60 s (qorqut/bootstrap/mcp_reconnect.py; the CLIs' own
# tool timeouts are 240 s, so they never bind first). After that the bridge reports a write as uncertain and the agent
# loses the whole reply, so a batch stops starting commands that could end past it. The runner lets one command take 45 s
# (browser.run); _REPLY_SECONDS is kept back for the bridge, the service hop and the reply itself.
_REQUEST_SECONDS = 60
_COMMAND_SECONDS = 45
_REPLY_SECONDS = 5
_BATCH_LIMIT = 10
# Above the largest budget read and observe take (24,000), so a reply asked for in full arrives in full.
_STDOUT_PER_COMMAND = 24_576
_STDOUT_PER_BATCH = 65_536
_STDERR_PER_COMMAND = 16_384
_TIMEOUT_MESSAGE = ("Browser command timed out; inspect the page before repeating a state-changing action. "
                    "Nothing is locked.")
_SESSION_ENSURE_BACKOFF = 30.0
logger = logging.getLogger(__name__)


class BrowserAccess:
    def __init__(self, runtime):
        from .windows_edge import WindowsEdge
        self.runtime = runtime
        instance = getattr(getattr(runtime, "paths", None), "instance_root", None)
        self.edge = WindowsEdge(instance_root=instance)
        self.turns = getattr(runtime, "browser_turns", None) or BrowserTurnQueue()
        self.targets = BrowserTargets(runtime)
        self.clock = time.monotonic
        self._session_ensure_lock = threading.Lock()
        self._session_ensure_epoch = 0
        self._session_ensure_until = 0.0

    def runtime_directory(self):
        from qorqut.installation import installation_config, component, app_manifest
        from qorqut.native_paths import root, folder_root
        native = root()
        if native is not None:
            return str(native / "browser")
        if folder_root() is not None:
            from qorqut.bootstrap.browser import installed_runtime
            return installed_runtime()
        manifest=app_manifest()
        if manifest and manifest.get('browser_runtime'):return manifest['browser_runtime']
        config = installation_config()
        return config['browser_runtime'] if config else str(component(self.runtime.paths, 'app') / 'tools/browser')

    def configured_control(self, principal, action, *, consumer_id=None, turn_id=None, lease_id=None):
        """Main-session access to the agent's configured browser is lease-free; nothing is stored."""
        browser_key = "configured:" + principal.id
        if action == "acquire":
            return {"turn": {"id": None, "lease_id": None, "state": "owning"},
                    "target": self._worker_target(browser_key, principal.id)}
        if action in {"renew", "release"}:
            return {"turn": {"id": None, "lease_id": None, "state": "owning" if action == "renew" else "released"}}
        raise DomainError("validation_error", "Unsupported configured browser action")

    @staticmethod
    def _digest(text):
        return hashlib.sha256(text.encode()).hexdigest()[:6]

    def native_handle(self, principal_id, consumer, surface_id=None):
        """Stateless handle: owner prefix plus a per-session label; it never expires. A handle for a managed desktop selected by
        id binds that surface in both parts, so it resolves to exactly that browser and to no other."""
        if surface_id is None:
            return "b" + self._digest("configured:" + principal_id) + self._digest(principal_id + ":" + consumer)
        return ("b" + self._digest("configured:" + principal_id + ":" + surface_id)
                + self._digest(principal_id + ":" + consumer + ":" + surface_id))

    def owns_native_handle(self, principal_id, handle):
        return (isinstance(handle, str) and re.fullmatch(r"b[a-f0-9]{12}", handle) is not None
                and handle[1:7] == self._digest("configured:" + principal_id))

    def native_target(self, principal_id, handle):
        """What a stateless native handle of this principal names: ``OWN`` (its configured browser), the surface ID of a managed
        desktop it selected, or ``None`` when the handle is not a stateless one of this principal."""
        if self.owns_native_handle(principal_id, handle):
            return OWN
        if not isinstance(handle, str) or re.fullmatch(r"b[a-f0-9]{12}", handle) is None:
            return None
        def names(selected):
            return handle[1:7] == self._digest("configured:" + principal_id + ":" + selected)
        return (next((surface for surface in DESKTOP_TARGETS if names(surface)), None)
                or next((agent for agent in self.worker_browsers(principal_id) if names(agent)), None))

    def worker_browsers(self, principal_id):
        """The active sessions whose tabs the configured Ordubashy may select, as ``{agent ID: name}``.
        Read afresh on every call, so a session that ended is no longer selectable and an issued handle stops resolving."""
        from . import setup
        from qorqut.agents.roles import SESSION_ROLE
        _owner, agents = setup.targets(self.runtime)
        return {agent["agent_id"]: agent["name"] for agent in agents
                if agent["role"] == SESSION_ROLE and agent["agent_id"] != principal_id}

    @staticmethod
    def _browser_owner(actor, browser_key):
        """The agent whose workspace configures a lease-free target: the caller, or the worker whose tabs the
        configured Ordubashy selected."""
        return browser_key.split(":", 1)[1] if browser_key.startswith("configured:") else actor.principal.id

    @contextmanager
    def _selected_worker(self, actor, owner):
        """A selected worker's browser that is missing or stopped is reported in words for Ordubashy, who can repair it."""
        try:
            yield
        except DomainError as error:
            if owner == actor.principal.id or error.code not in {
                    "browser_not_configured", "browser_configuration_invalid", "browser_not_ready"}:
                raise
            raise DomainError(error.code, "The Shared browser is not usable for that worker now. Run agent_browser_manage with "
                              "action ensure or repair, then try again.") from None

    def _native(self, actor, action, body, browser_key, handle):
        """Configured browsers are lease-free: no turn, lease, fence or durable intent gates a call."""
        if not isinstance(handle, str) or not re.fullmatch(r"b[a-f0-9]{12}", handle):
            raise DomainError("forbidden", "Browser handle is unavailable for this caller")
        if action == "command":
            return self._native_command(actor, body, browser_key, handle)
        if action == "artifact":
            return self._read_artifact(actor.principal.id, handle, body)
        if action == "acquire":
            owner = self._browser_owner(actor, browser_key)
            with self._selected_worker(actor, owner):
                self._acquire_target(actor, browser_key, owner)
            return {"status": "owning", "handle": handle}
        return {"status": "released" if action == "release" else "owning"}

    def _acquire_target(self, actor, browser_key, owner):
        """Resolve the target on acquire; for an unconnected session agent, run owner-side ensure once and retry once."""
        try:
            return self._worker_target(browser_key, owner)
        except DomainError as error:
            if (error.code != "browser_not_configured" or owner != actor.principal.id
                    or getattr(self.runtime, "browser_manager", None) is None
                    or not self._is_session_agent(actor.principal.id)):
                raise
            if not self._ensure_session_browser():
                raise
            try:
                target = self._worker_target(browser_key, owner)
            except DomainError:
                self._set_session_ensure_backoff(failed=True)
                raise error from None
            self._set_session_ensure_backoff(failed=False)
            return target

    def _is_session_agent(self, principal_id):
        from qorqut.agents.global_scope import active_global
        from qorqut.agents.roles import SESSION_ROLE
        with self.runtime.database.read() as uow:
            data = active_global(uow.connection, principal_id)
        return data is not None and data["role"]["id"] == SESSION_ROLE

    def _ensure_lock(self):
        lock = getattr(self, "_session_ensure_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._session_ensure_lock = lock
        return lock

    def _set_session_ensure_backoff(self, *, failed):
        clock = getattr(self, "clock", time.monotonic)
        with self._ensure_lock():
            self._session_ensure_until = clock() + _SESSION_ENSURE_BACKOFF if failed else 0.0

    def _ensure_session_browser(self):
        """Run owner-side browser ensure once at a time with short failure backoff; returns True when acquire should retry."""
        manager = getattr(self.runtime, "browser_manager", None)
        if manager is None:
            return False
        clock = getattr(self, "clock", time.monotonic)
        seen_epoch = getattr(self, "_session_ensure_epoch", 0)
        with self._ensure_lock():
            epoch = getattr(self, "_session_ensure_epoch", 0)
            if seen_epoch != epoch:
                return True
            if clock() < getattr(self, "_session_ensure_until", 0.0):
                return False
            try:
                ran = self._run_owner_ensure(manager)
            except Exception as exc:
                if isinstance(exc, DomainError):
                    logger.debug("Automatic session browser ensure failed (%s)", exc.code)
                else:
                    logger.warning("Automatic session browser ensure failed", exc_info=True)
                self._session_ensure_until = clock() + _SESSION_ENSURE_BACKOFF
                return False
            if not ran:
                self._session_ensure_until = clock() + _SESSION_ENSURE_BACKOFF
                return False
            self._session_ensure_epoch = epoch + 1
            self._session_ensure_until = 0.0
            return True

    def _run_owner_ensure(self, manager):
        from qorqut.management.identity import installation_owner
        from . import setup
        with self.runtime.database.read() as uow:
            owner = installation_owner(uow)
        if not owner:
            return False
        status = manager.manage(owner, {"action": "status"}, owner_control=True)
        if status.get("state") not in setup.SETUP_STATES or status.get("stop_requested"):
            return False
        manager.manage(
            owner,
            {"action": "ensure"},
            owner_control=True,
            idempotency_key="session-browser-" + str(uuid.uuid4()),
        )
        return True

    def _native_command(self, actor, body, browser_key, handle):
        from qorqut.bootstrap import browser
        command, commands = body.get("command"), body.get("commands")
        if commands is not None:
            if command is not None:
                raise DomainError("validation_error", "Give command or commands, not both")
            return self._native_batch(actor, body, browser_key, handle, commands)
        if command is None:
            raise DomainError("validation_error", "Give command (one command) or commands (1 to %d commands in one call)" % _BATCH_LIMIT)
        if not isinstance(command, list) or not command or any(not isinstance(item, str) for item in command):
            raise DomainError("validation_error", "command must be a non-empty list of strings")
        run = self._runner(actor, command)
        workspace = self._artifact_root(actor.principal.id, handle)
        owner = self._browser_owner(actor, browser_key)
        before = self._artifact_state(workspace)
        try:
            with self._selected_worker(actor, owner):
                with self._managed_use(browser_key):
                    # Read with the use lock held: a management action waits for it, so this command cannot be run
                    # against a browser that is being restarted or replaced.
                    target = self._worker_target(browser_key, owner)
                    code, stdout, errors = run(workspace, command, target=(target["cdp_endpoint"],
                        browser.runtime_executable(target["runtime_dir"])), instance=target["instance"], capture=True,
                        pinned=bool(target.get("shared")))
        except browser.BrowserTimeout:
            raise DomainError("browser_timeout", _TIMEOUT_MESSAGE) from None
        except browser.BrowserError as exc:
            raise DomainError("browser_failed", str(exc)) from None
        result = {"exit_code": code, "stdout": stdout[-65_536:], "stderr": errors[-16_384:],
                  "artifacts": self._artifact_handles(workspace, actor.principal.id, handle, before)}
        action_id = body.get("action_id") or body.get("idempotency_key")
        if action_id:
            result["action"] = {"action_id": action_id, "state": "succeeded" if code == 0 else "failed"}
        return {key: value for key, value in result.items() if value or key in {"exit_code", "stdout"}}

    def _native_batch(self, actor, body, browser_key, handle, commands):
        """Several commands in one call, in order, under one use lock and one target read, so a switch between the own and
        a Shared browser cannot fall between them. The run stops at the first command that exits non-zero, times out or
        fails, or when the next one could end past the request's time. A timeout is reported, not raised: the agent has to
        see what already ran before it repeats anything. Only what could not start at all raises, as a single command does."""
        from qorqut.bootstrap import browser
        if (not isinstance(commands, list) or not 1 <= len(commands) <= _BATCH_LIMIT
                or any(not isinstance(command, list) or not command or any(not isinstance(item, str) for item in command)
                       for command in commands)):
            raise DomainError("validation_error", "commands must be a list of 1 to %d commands, each a non-empty list of strings"
                              % _BATCH_LIMIT)
        # Every command is checked before the first one runs: a refused tenth must not leave nine half-done steps.
        from . import captcha, download, tab_reference
        for index, command in enumerate(commands):
            if captcha.is_command(command):
                raise DomainError("validation_error", f"commands[{index}]: captcha goes in a call of its own, as command.")
            if download.is_command(command):
                raise DomainError("validation_error", f"commands[{index}]: download goes in a call of its own, as command.")
            if tab_reference.is_command(command):
                raise DomainError("validation_error", f"commands[{index}]: tab-reference goes in a call of its own, as command.")
            try:
                browser.validate_arguments(command)
            except browser.BrowserError as exc:
                raise DomainError("validation_error", f"commands[{index}]: {exc}") from exc
        workspace = self._artifact_root(actor.principal.id, handle)
        owner = self._browser_owner(actor, browser_key)
        before = self._artifact_state(workspace)
        started = self.clock()
        results, stopped, kept = [], None, 0
        try:
            with self._selected_worker(actor, owner):
                with self._managed_use(browser_key):
                    # Read with the use lock held, as a single command does.
                    target = self._worker_target(browser_key, owner)
                    runtime_target = (target["cdp_endpoint"], browser.runtime_executable(target["runtime_dir"]))
                    for index, command in enumerate(commands):
                        if index and self.clock() - started + _COMMAND_SECONDS > _REQUEST_SECONDS - _REPLY_SECONDS:
                            stopped = {"index": index, "reason": "time_budget", "not_run": len(commands) - index,
                                       "message": "Stopped before command %d: the request's time is nearly used up. "
                                                  "Send the commands that were not run in a new call." % index}
                            break
                        try:
                            code, stdout, errors = browser.run(workspace, command, target=runtime_target,
                                                               instance=target["instance"], capture=True,
                                                               pinned=bool(target.get("shared")))
                        except browser.BrowserTimeout:
                            stopped = {"index": index, "reason": "browser_timeout", "not_run": len(commands) - index - 1,
                                       "message": _TIMEOUT_MESSAGE}
                            break
                        except browser.BrowserError as exc:
                            if not index:
                                raise
                            # The runner refuses before it launches anything, so this command never started.
                            stopped = {"index": index, "reason": "browser_failed", "not_run": len(commands) - index,
                                       "message": str(exc)}
                            break
                        except Exception as exc:
                            if not index:
                                raise
                            # Anything else after the first command must not lose what the earlier ones did. Whether
                            # this command reached the page is unknown.
                            stopped = {"index": index, "reason": "browser_failed", "not_run": len(commands) - index - 1,
                                       "effect_uncertain": True,
                                       "message": f"Command {index} failed unexpectedly ({type(exc).__name__}); it may or "
                                                  "may not have reached the page. Look at the page before repeating it."}
                            break
                        # The start of the output is kept: read, observe and snapshot put the address, title and first
                        # refs there, and a reply cut at its head cannot be used.
                        limit = min(_STDOUT_PER_COMMAND, _STDOUT_PER_BATCH - kept)
                        cut = len(stdout) > limit
                        stdout = stdout[:limit] if cut else stdout
                        kept += len(stdout)
                        entry = {"command": command, "exit_code": code, "stdout": stdout}
                        if errors:
                            entry["stderr"] = errors[-_STDERR_PER_COMMAND:]
                        if cut:
                            entry["truncated"] = True
                        results.append(entry)
                        if code:
                            stopped = {"index": index, "reason": "exit_code", "not_run": len(commands) - index - 1,
                                       "message": f"Command {index} exited with code {code}."}
                            break
        except browser.BrowserError as exc:
            raise DomainError("browser_failed", str(exc)) from None
        if stopped and stopped["not_run"] and stopped["reason"] in {"exit_code", "browser_timeout"}:
            stopped["message"] += " The later commands were not run."
        result = {"results": results}
        if results:
            result["exit_code"] = results[-1]["exit_code"]
        if stopped:
            result["stopped"] = stopped
        artifacts = self._artifact_handles(workspace, actor.principal.id, handle, before)
        if artifacts:
            result["artifacts"] = artifacts
        action_id = body.get("action_id") or body.get("idempotency_key")
        if action_id:
            state = ("uncertain" if stopped and (stopped["reason"] == "browser_timeout" or stopped.get("effect_uncertain"))
                     else "failed" if stopped else "succeeded")
            result["action"] = {"action_id": action_id, "state": state}
        return result

    def _runner(self, actor, command):
        """What runs a checked command: ``agent-browser`` for a page command, the server itself for ``captcha``,
        ``download`` and ``tab-reference``."""
        from qorqut.bootstrap import browser
        from . import captcha, download, tab_reference
        if captcha.is_command(command):
            return captcha.runner(self.runtime, actor.principal.id)
        if download.is_command(command):
            return download.runner(self.runtime, actor.principal.id)
        if tab_reference.is_command(command):
            return tab_reference.runner()
        try:
            browser.validate_arguments(command)
        except browser.BrowserError as exc:
            raise DomainError("validation_error", str(exc)) from exc
        return browser.run

    def tool(self, actor, action, body):
        """Agent-facing browser calls carry only a short, persisted handle."""
        from .handles import BrowserHandles
        if action == "list":
            return self.catalog(actor)
        edge_result = self.edge.tool(actor, action, body)
        if edge_result is not None:
            return edge_result
        # Keep prepared v1 callers usable until their role is published/adopted.
        # A handle is always resolved through its binding; it never downgrades.
        if body.get("handle") is None and body.get("protocol", "legacy") == "legacy":
            return self.worker(actor, action, body)
        return BrowserHandles(self).call(actor, action, body)

    def authorize_ordubashy(self, actor):
        """Fresh proof that this call is the configured Ordubashy's current registered session, whose role selects browser
        control and may use ``browser_turn``. Selecting a browser other than one's own is his alone."""
        if not actor.registration_id or not actor.credential_id:
            raise DomainError("forbidden", "Browser selection requires a registered agent session")
        from qorqut.bootstrap.browser import SKILL_NAME
        from qorqut.management.identity import configured_ordubashy
        from qorqut.service.browser_surfaces import GLOBAL_ROLES
        from qorqut.transport.auth import current_agent_credential
        resolver, application = self.runtime.resolver, self.runtime.application
        with self.runtime.database.read() as uow:
            try:
                current_agent_credential(uow.connection, actor, now=time.time())
            except DomainError:
                raise DomainError("forbidden", "Browser selection requires the current credential and machine registration") from None
            row = uow.repository("principals").get(actor.principal.id)
            if row is None or row["kind"] != "agent" or not row["active"]:
                raise DomainError("forbidden", "Browser selection requires an active agent")
            profile, _row = resolver.profile(actor.principal, connection=uow.connection)
            if profile.data["role"]["id"] not in GLOBAL_ROLES:
                raise DomainError("forbidden", "Browser selection is limited to active Global agents")
            if configured_ordubashy(uow) != actor.principal.id:
                raise DomainError("forbidden", "Browser selection by id is limited to the configured Ordubashy")
            package = resolver.catalog.get("role", profile.data["role"])
            if SKILL_NAME not in {skill["name"] for skill in package.skills}:
                raise DomainError("forbidden", "The current role does not select browser control")
        # Identity and policy only: the same operation permission the MCP bridge checks.
        context = resolver.runtime_context(actor.principal, session_registration_id=actor.registration_id)
        descriptor = self.runtime.registry.get(BROWSER_OPERATION)
        with self.runtime.database.read() as uow:
            application.authorize(context, descriptor, (), uow,
                                  namespace=application.namespace(context, descriptor, {"action": "status"}))

    def catalog(self, actor):
        """The browsers the configured Ordubashy can select by id, as ``{id, label}``: the managed Global desktops, then each
        session's tabs in the Shared browser under the session's agent ID. Read only: it takes no turn, lease or handle and returns no URL or endpoint."""
        self.authorize_ordubashy(actor)
        with self.runtime.database.read() as uow:
            browsers = self.targets.catalog(uow, actor.principal.id)
        if self.edge.browser_agent == actor.principal.id and (self.edge.preferred(actor.principal.id) or self.edge.state(actor.principal.id)):
            browsers = [{"id": "windows-edge", "label": "Windows Edge"}] + browsers
        return {"browsers": browsers + [{"id": agent, "label": self._worker_label(agent, name)}
                                        for agent, name in self.worker_browsers(actor.principal.id).items()]}

    def _worker_label(self, agent, name):
        """A worker's entry is its tabs in the Shared browser. A worker that is not connected to it yet (or whose record
        cannot be read) is named plainly; ``agent_browser_manage`` reports why and connects it."""
        from .agent_browsers import uses_shared
        try:
            shared = uses_shared(self.runtime.paths, agent)
        except DomainError:
            shared = False
        return f"Shared browser, {name}'s tabs" if shared else f"{name}'s browser"

    def _selected(self, actor, action, handle, body):
        """The managed desktop (surface ID) or the worker (agent ID) whose browser a native call addresses, or ``None`` for
        the caller's own configured browser.

        On acquire ``browser_id`` selects it; afterwards only the handle does, and a ``browser_id`` that is not exactly the
        handle's browser is refused. Selecting a browser other than one's own is the configured Ordubashy's, proved afresh on
        every call."""
        browser_id, principal_id = body.get("browser_id"), actor.principal.id
        if handle is not None:
            target = self.native_target(principal_id, handle)
            if target not in {None, OWN}:
                self.authorize_ordubashy(actor)
            if browser_id is not None and not self._names(actor, target, browser_id):
                raise DomainError("forbidden", "Browser handle selectors cannot be changed")
            return None if target in {None, OWN} else target
        if browser_id is None:
            return None
        if action != "acquire":
            raise DomainError("validation_error", "browser_id is accepted only on acquire; later calls use the returned handle")
        if body.get("protocol") != "handles":
            raise DomainError("validation_error", "Selecting a browser by id requires protocol=handles")
        self.authorize_ordubashy(actor)
        registry = self.targets.registry()
        if browser_id in self.targets.own_surfaces(registry, principal_id):
            return None
        if browser_id in self.worker_browsers(principal_id):
            return browser_id
        surface = registry["surfaces"].get(browser_id) if registry else None
        if browser_id not in DESKTOP_TARGETS or not surface or surface["kind"] != "browser":
            raise DomainError("not_found", "No such browser; list the available browsers first")
        return browser_id

    def _names(self, actor, target, browser_id):
        """Whether ``browser_id`` is exactly the browser a stateless handle's target names."""
        if target == OWN:
            return browser_id in self.targets.own_surfaces(self.targets.registry(), actor.principal.id)
        return target is not None and browser_id == target

    def worker(self, actor, action, body, *, handle=None):
        """Browser operations over the authenticated MCP connection: the caller's configured browser or a managed desktop."""
        if action not in {"acquire", "status", "command", "checkpoint", "renew", "release", "artifact", "reconcile"}:
            raise DomainError("validation_error", "Unsupported browser action")
        if body.get("project_id") is not None:
            raise DomainError("validation_error", "browser_turn takes no project_id; projects have no browsers")
        import uuid
        if not actor.registration_id or not actor.credential_id:
            raise DomainError("forbidden", "Native MCP browser access requires a registered agent's configured browser")
        browser_id = body.get("browser_id")
        selected = self._selected(actor, action, handle, body)
        browser_key = ("configured:" + actor.principal.id if selected is None
                       else DESKTOP_KEY + selected if selected in DESKTOP_TARGETS else "configured:" + selected)
        if body.get("browser_key") not in {None, browser_key}:
            raise DomainError("forbidden", "Native browser access is limited to this agent's configured target")
        if handle is None:
            try:
                consumer = "default" if body.get("consumer_id") is None else str(uuid.UUID(body["consumer_id"]))
            except (ValueError, TypeError, AttributeError):
                raise DomainError("validation_error", "consumer_id must be a UUID") from None
            handle = self.native_handle(actor.principal.id, consumer, selected)
        receipt = self._native(actor, action, body, browser_key, handle)
        return receipt if browser_id is None or action != "acquire" else {**receipt, "browser_id": browser_id}

    @contextmanager
    def _managed_use(self, browser_key):
        """Shared hold of a registered agent browser's use lock for one command, so a manager's restart or stop is refused
        while it runs. Any other target, and any configured browser nobody registered, is untouched."""
        if not browser_key.startswith("configured:"):
            yield
            return
        from .agent_browsers import command_use
        with command_use(self.runtime.paths, browser_key.split(":", 1)[1]):
            yield

    def _read_artifact(self, owner_id, turn_id, body):
        handle = body.get("artifact_handle")
        artifact, relative = self._artifact_path(owner_id, turn_id, handle)
        offset = body.get("offset", 0)
        limit = body.get("limit", 65_536)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 65_536:
            raise DomainError("validation_error", "Artifact offset and limit are bounded integers")
        size = artifact.stat().st_size
        mime_type = mimetypes.guess_type(artifact.name)[0] or "application/octet-stream"
        if mime_type.startswith("image/"):
            if size > 32 * 1024 * 1024:
                raise DomainError("artifact_too_large", "Image artifact exceeds the safe delivery limit")
            encoded = base64.b64encode(artifact.read_bytes()).decode("ascii")
            return {"artifact_handle": handle, "artifact_path": relative, "mime_type": mime_type,
                    "size": size, "encoding": "base64", "content_base64": encoded,
                    # The MCP transport removes this private envelope
                    # from JSON and emits it as ImageContent instead.
                    "_mcp_images": [{"data": encoded, "mime_type": mime_type}]}
        if size > 32 * 1024 * 1024:
            raise DomainError("artifact_too_large", "Text artifact exceeds the safe delivery limit")
        content = artifact.read_bytes().decode("utf-8", errors="replace")
        page = content[offset:offset + limit]
        next_offset = offset + len(page) if offset + len(page) < len(content) else None
        return {"artifact_handle": handle, "artifact_path": relative, "mime_type": "text/plain",
                "size": size, "offset": offset, "content": page, "next_offset": next_offset}

    def _artifact_root(self, assignment_id, turn_id):
        return self.runtime.paths.runtime / "browser-turns" / assignment_id / turn_id

    def _artifact_state(self, workspace):
        """Each file under a command's folder with its size and change time, to tell afterwards what the command wrote."""
        root = workspace.resolve()
        state = {}
        try:
            paths = sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix())
        except OSError:
            return state
        for path in paths:
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                stat = path.stat()
                state[path.relative_to(root).as_posix()] = (stat.st_size, stat.st_mtime_ns)
            except (OSError, ValueError):
                continue
        return state

    def _artifact_handles(self, workspace, assignment_id, turn_id, before):
        """The files this command created or changed. Files from earlier commands stay readable through their handles
        but are not listed again: an agent's folder never empties, and listing it with every reply
        put the same 64 entries (about 20,000 characters) on each click."""
        items = []
        for relative, (size, changed) in self._artifact_state(workspace).items():
            name = relative.rsplit("/", 1)[-1]
            if name in _BOOKKEEPING_FILES or name.endswith(".meta.json") or before.get(relative) == (size, changed):
                continue
            if size > 32 * 1024 * 1024:
                continue
            items.append({"artifact_handle": f"browser-artifact:{assignment_id}:{turn_id}:{relative}",
                          "artifact_path": relative, "mime_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
                          "size": size})
            if len(items) >= 64:
                break
        return items

    def _artifact_path(self, assignment_id, turn_id, handle):
        prefix = f"browser-artifact:{assignment_id}:{turn_id}:"
        if not isinstance(handle, str) or not handle.startswith(prefix):
            raise DomainError("forbidden", "Artifact handle is not bound to this browser turn")
        relative = handle[len(prefix):]
        if not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise DomainError("forbidden", "Artifact handle is outside the assignment browser workspace")
        root = self._artifact_root(assignment_id, turn_id).resolve()
        artifact = (root / relative).resolve()
        if not artifact.is_relative_to(root) or artifact.is_symlink() or not artifact.is_file():
            raise DomainError("not_found", "Browser artifact does not exist")
        return artifact, relative

    def _worker_target(self, browser_key, parent_principal_id):
        """The target's current identity: an own configured browser or a managed Global desktop."""
        if browser_key.startswith(DESKTOP_KEY):
            return self.targets.desktop_target(browser_key, self.runtime_directory())
        if browser_key.startswith("configured:"):
            from qorqut.bootstrap import browser
            with self.runtime.database.read() as uow:
                profile = uow.connection.execute("SELECT 1 FROM agent_profiles WHERE agent_id=?",
                                                 (parent_principal_id,)).fetchone()
            if profile is None:
                raise DomainError("operation_unavailable", "The configured browser workspace is unavailable")
            workspace = agent_workspace_of(self.runtime.paths, parent_principal_id)
            try:
                endpoint, executable = browser.load_target(workspace)
            except browser.BrowserNotConfigured:
                from . import managed_chrome
                if not managed_chrome.chrome_available(self.runtime.paths.runtime):
                    raise DomainError("google_chrome_needed", managed_chrome.GOOGLE_CHROME_NEEDED_FOR_AGENT) from None
                raise DomainError("browser_not_configured", self.runtime.resolver.require_agentic_view().runtime_instructions().render('browser-worker-unconfigured')) from None
            except browser.BrowserError as exc:
                raise DomainError("browser_configuration_invalid", "Your configured browser is unusable (" + str(exc) +
                                  self.runtime.resolver.require_agentic_view().runtime_instructions().render('browser-worker-repair')) from None
            return {"cdp_endpoint": endpoint, "generation": "configured", "instance": browser_key,
                    "runtime_dir": str(browser.runtime_directory(executable)), "browser_key": browser_key,
                    "shared": self._shared_target(parent_principal_id, workspace, endpoint)}
        raise DomainError("forbidden", "Browser target is not an approved configured target")

    def _shared_target(self, agent_id, workspace, endpoint):
        """Whether the agent's target is the Shared browser. The agent's saved choice and its target file must agree, and a
        Shared target must name the Shared browser as it is recorded now: an agent is never sent to another browser."""
        from .agent_browsers import shared_target, uses_shared
        from qorqut.bootstrap import browser
        chosen, marked = uses_shared(self.runtime.paths, agent_id), browser.target_shared(workspace)
        expected = shared_target(self.runtime.paths) if chosen else None
        if chosen != marked or (chosen and (expected is None or expected["cdp_endpoint"] != endpoint)):
            raise DomainError("browser_configuration_invalid", "Your browser target file does not match your saved browser "
                              "record, so no browser was used. Ordubashy repairs it with agent_browser_manage (action repair).")
        return chosen
