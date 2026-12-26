import base64, hashlib, logging, mimetypes, re, threading, time, uuid
from contextlib import contextmanager
from pathlib import Path

from qorqut import installation, native_paths
from qorqut.bootstrap import browser
from qorqut.composition.locations import agent_workspace_of
from qorqut_operations.contracts import DomainError

from . import agent_browsers, captcha, download, handles, managed_chrome, setup, tab_reference
from .operations import BROWSER_OPERATION
from .targets import DESKTOP_KEY, DESKTOP_TARGETS, BrowserTargets

OWN = "own"
CONFIGURED = "configured:"
# A batch starts no command that could end after an MCP request's 60 seconds, less those the reply takes.
_REQUEST_SECONDS = 60
_COMMAND_SECONDS = 45
_REPLY_SECONDS = 5
STDOUT_LIMIT, STDERR_LIMIT, ARTIFACT_LIMIT = 65_536, 16_384, 32 * 1024 * 1024
TIMEOUT_MESSAGE = "Browser command timed out; inspect the page before repeating a state-changing action. Nothing is locked."
_SESSION_ENSURE_BACKOFF = 30.0
logger = logging.getLogger(__name__)


def forbidden(message):
    return DomainError("forbidden", message)


def digest(*parts):
    return hashlib.sha256(":".join(parts).encode()).hexdigest()[:6]


def _is_command(value):
    return isinstance(value, list) and bool(value) and all(isinstance(item, str) for item in value)


class BrowserAccess:
    """A browser key is ``configured:<agent>``, that agent's tabs in the Shared browser, or ``desktop:<surface>``."""

    clock = time.monotonic
    ensure_lock = threading.Lock()
    ensures, ensure_after = 0, 0.0

    def __init__(self, runtime):
        self.runtime = runtime
        self.targets = BrowserTargets(runtime)

    def runtime_directory(self):
        if native_paths.root() is not None:
            return str(native_paths.root() / "browser")
        if native_paths.folder_root() is not None:
            return browser.installed_runtime()
        found = (installation.app_manifest() or {}).get('browser_runtime')
        if found:
            return found
        config = installation.installation_config()
        return config['browser_runtime'] if config else str(installation.component(self.runtime.paths, 'app') / 'tools/browser')

    def configured_control(self, principal):
        """Lease-free; nothing is stored, renewed or released."""
        return {"turn": {"id": None, "lease_id": None, "state": "owning"},
                "target": self._worker_target(CONFIGURED + principal.id, principal.id)}

    def native_handle(self, principal_id, consumer, surface_id=None):
        selected = () if surface_id is None else (surface_id,)
        return "b" + digest("configured", principal_id, *selected) + digest(principal_id, consumer, *selected)

    @staticmethod
    def names(handle, *named):
        return (isinstance(handle, str) and re.fullmatch(r"b[a-f0-9]{12}", handle) is not None
                and (not named or handle[1:7] == digest("configured", *named)))

    def native_target(self, principal_id, handle):
        """``OWN``, a desktop or agent ID, or None for no handle of this principal."""
        if not self.names(handle):
            return None
        if self.names(handle, principal_id):
            return OWN

        def named(selectable):
            return next((selected for selected in selectable if self.names(handle, principal_id, selected)), None)

        return named(DESKTOP_TARGETS) or named(self.worker_browsers(principal_id))

    def worker_browsers(self, principal_id):
        from qorqut.agents.roles import SESSION_ROLE
        return {agent["agent_id"]: agent["name"] for agent in setup.targets(self.runtime)[1]
                if agent["role"] == SESSION_ROLE and agent["agent_id"] != principal_id}

    @staticmethod
    def browser_owner(actor, browser_key):
        return browser_key.removeprefix(CONFIGURED) if browser_key.startswith(CONFIGURED) else actor.principal.id

    @contextmanager
    def selected_worker(self, actor, owner):
        try:
            yield
        except DomainError as error:
            if owner == actor.principal.id or error.code not in {
                    "browser_not_configured", "browser_configuration_invalid", "browser_not_ready"}:
                raise
            raise DomainError(error.code, "The Shared browser is not usable for that worker now. Run agent_browser_manage with "
                              "action ensure or repair, then try again.") from None

    def acquire_target(self, actor, browser_key):
        owner = self.browser_owner(actor, browser_key)
        with self.selected_worker(actor, owner):
            try:
                self._worker_target(browser_key, owner)
            except DomainError as error:
                if (error.code != "browser_not_configured" or owner != actor.principal.id
                        or getattr(self.runtime, "browser_manager", None) is None
                        or not self.is_session_agent(owner) or not self.ensure_session_browser()):
                    raise
                try:
                    self._worker_target(browser_key, owner)
                except DomainError:
                    self.back_off(True)
                    raise error from None
                self.back_off(False)

    def is_session_agent(self, principal_id):
        from qorqut.agents.global_scope import active_global
        from qorqut.agents.roles import SESSION_ROLE
        with self.runtime.database.read() as uow:
            data = active_global(uow.connection, principal_id)
        return data is not None and data["role"]["id"] == SESSION_ROLE

    def back_off(self, failed):
        self.ensure_after = self.clock() + _SESSION_ENSURE_BACKOFF if failed else 0.0

    def ensure_session_browser(self):
        seen = self.ensures
        with self.ensure_lock:
            if seen != self.ensures:
                return True
            if self.clock() < self.ensure_after:
                return False
            done = False
            try:
                done = self.run_owner_ensure()
            except DomainError as exc:
                logger.debug("Automatic session browser ensure failed (%s)", exc.code)
            except Exception:
                logger.warning("Automatic session browser ensure failed", exc_info=True)
            self.ensures += done
            self.back_off(not done)
            return done

    def run_owner_ensure(self):
        from qorqut.management.identity import installation_owner
        with self.runtime.database.read() as uow:
            owner = installation_owner(uow)
        if not owner:
            return False
        manage = self.runtime.browser_manager.manage
        status = manage(owner, {"action": "status"}, owner_control=True)
        if status.get("state") not in setup.SETUP_STATES or status.get("stop_requested"):
            return False
        manage(owner, {"action": "ensure"}, owner_control=True, idempotency_key=f"session-browser-{uuid.uuid4()}")
        return True

    def _native_command(self, actor, body, browser_key, handle):
        command, commands = body.get("command"), body.get("commands")
        if commands is not None and command is not None:
            raise DomainError("validation_error", "Give command or commands, not both")
        if commands is None and command is None:
            raise DomainError("validation_error", "Give command (one command) or commands (1 to 10 commands in one call)")
        if commands is None:
            if not _is_command(command):
                raise DomainError("validation_error", "command must be a non-empty list of strings")
            run = self._runner(actor, command)
        else:
            self.check_batch(commands)
        workspace = self._artifact_root(actor.principal.id, handle)
        before = self.artifact_state(workspace)
        started = self.clock()
        owner = self.browser_owner(actor, browser_key)
        try:
            with self.selected_worker(actor, owner), self._managed_use(browser_key):
                # Read with the use lock held, so that no management action replaces the browser under the command.
                target = self._worker_target(browser_key, owner)
                options = {"target": (target["cdp_endpoint"], browser.runtime_executable(target["runtime_dir"])),
                           "instance": target["instance"], "capture": True, "pinned": bool(target.get("shared"))}
                if commands is None:
                    code, stdout, errors = run(workspace, command, **options)
                    result = {"exit_code": code, "stdout": stdout[-STDOUT_LIMIT:], "stderr": errors[-STDERR_LIMIT:]}
                    state = "failed" if code else "succeeded"
                else:
                    result, state = self.run_batch(workspace, commands, options, started)
        except browser.BrowserTimeout:
            raise DomainError("browser_timeout", TIMEOUT_MESSAGE) from None
        except browser.BrowserError as exc:
            raise DomainError("browser_failed", str(exc)) from None
        result["artifacts"] = self._artifact_handles(workspace, actor.principal.id, handle, before)
        action_id = body.get("action_id") or body.get("idempotency_key")
        if action_id:
            result["action"] = {"action_id": action_id, "state": state}
        return {key: value for key, value in result.items() if value or key in {"exit_code", "stdout", "results"}}

    def check_batch(self, commands):
        if not isinstance(commands, list) or not 1 <= len(commands) <= 10 or not all(map(_is_command, commands)):
            raise DomainError("validation_error", "commands must be a list of 1 to 10 commands, each a non-empty list of strings")
        for index, command in enumerate(commands):
            for alone in (captcha, download, tab_reference):
                if alone.is_command(command):
                    raise DomainError("validation_error", f"commands[{index}]: {command[0]} goes in a call of its own, as command.")
            self.validate(command, f"commands[{index}]: ")

    def run_batch(self, workspace, commands, options, started):
        """Only a first command that could not start raises: later the agent has to see what already ran."""
        result, kept, state = {"results": []}, 0, "succeeded"
        for index, command in enumerate(commands):
            later, reason, uncertain = len(commands) - index - 1, None, {}
            not_run = " The later commands were not run." if later else ""
            try:
                if index and self.clock() - started + _COMMAND_SECONDS > _REQUEST_SECONDS - _REPLY_SECONDS:
                    reason, later = "time_budget", later + 1
                    message = (f"Stopped before command {index}: the request's time is nearly used up. "
                               "Send the commands that were not run in a new call.")
                else:
                    code, stdout, errors = browser.run(workspace, command, **options)
            except browser.BrowserTimeout:
                reason, message, state = "browser_timeout", TIMEOUT_MESSAGE + not_run, "uncertain"
            except Exception as exc:
                if not index:
                    raise
                reason = "browser_failed"
                if isinstance(exc, browser.BrowserError):  # refused before anything was launched
                    message, later = str(exc), later + 1
                else:
                    message = (f"Command {index} failed unexpectedly ({type(exc).__name__}); it may or may not have reached the page. "
                               "Look at the page before repeating it.")
                    uncertain, state = {"effect_uncertain": True}, "uncertain"
            if not reason:
                # The start is kept: it has the address, title and first refs.
                limit = min(24_576, STDOUT_LIMIT - kept)
                kept += min(len(stdout), limit)
                result["results"].append({"command": command, "exit_code": code, "stdout": stdout[:limit],
                                          **({"stderr": errors[-STDERR_LIMIT:]} if errors else {}),
                                          **({"truncated": True} if len(stdout) > limit else {})})
                result["exit_code"] = code
                if not code:
                    continue
                reason, message = "exit_code", f"Command {index} exited with code {code}." + not_run
            result["stopped"] = {"index": index, "reason": reason, "not_run": later, **uncertain, "message": message}
            return result, "failed" if state == "succeeded" else state
        return result, state

    @staticmethod
    def validate(command, place=""):
        try:
            browser.validate_arguments(command)
        except browser.BrowserError as exc:
            raise DomainError("validation_error", f"{place}{exc}") from exc

    def _runner(self, actor, command):
        for own in (captcha, download):
            if own.is_command(command):
                return own.runner(self.runtime, actor.principal.id)
        if tab_reference.is_command(command):
            return tab_reference.runner()
        self.validate(command)
        return browser.run

    def tool(self, actor, action, body):
        if action == "list":
            return self.catalog(actor)
        if body.get("handle") is None and body.get("protocol", "legacy") == "legacy":
            return self.worker(actor, action, body)
        return handles.BrowserHandles(self).call(actor, action, body)

    def authorize_ordubashy(self, actor):
        if not actor.registration_id or not actor.credential_id:
            raise forbidden("Browser selection requires a registered agent session")
        from qorqut.management.identity import configured_ordubashy
        from qorqut.service.browser_surfaces import GLOBAL_ROLES
        from qorqut.transport.auth import current_agent_credential
        resolver, application = self.runtime.resolver, self.runtime.application
        with self.runtime.database.read() as uow:
            try:
                current_agent_credential(uow.connection, actor, now=time.time())
            except DomainError:
                raise forbidden("Browser selection requires the current credential and machine registration") from None
            row = uow.repository("principals").get(actor.principal.id)
            if row is None or row["kind"] != "agent" or not row["active"]:
                raise forbidden("Browser selection requires an active agent")
            role = resolver.profile(actor.principal, connection=uow.connection)[0].data["role"]
            if role["id"] not in GLOBAL_ROLES:
                raise forbidden("Browser selection is limited to active Global agents")
            if configured_ordubashy(uow) != actor.principal.id:
                raise forbidden("Browser selection by id is limited to the configured Ordubashy")
            if browser.SKILL_NAME not in {skill["name"] for skill in resolver.catalog.get("role", role).skills}:
                raise forbidden("The current role does not select browser control")
        context = resolver.runtime_context(actor.principal, session_registration_id=actor.registration_id)
        descriptor = self.runtime.registry.get(BROWSER_OPERATION)
        with self.runtime.database.read() as uow:
            application.authorize(context, descriptor, (), uow,
                                  namespace=application.namespace(context, descriptor, {"action": "status"}))

    def catalog(self, actor):
        self.authorize_ordubashy(actor)
        browsers = self.targets.catalog()
        for agent, name in self.worker_browsers(actor.principal.id).items():
            try:
                shared = agent_browsers.uses_shared(self.runtime.paths, agent)
            except DomainError:
                shared = False
            browsers = [*browsers, {"id": agent, "label": f"Shared browser, {name}'s tabs" if shared else f"{name}'s browser"}]
        return {"browsers": browsers}

    def selected(self, actor, action, handle, body):
        """The desktop or agent ID a call addresses, or None for the caller's own browser."""
        browser_id, principal_id = body.get("browser_id"), actor.principal.id

        def own():
            return self.targets.own_surfaces(self.targets.registry(), principal_id)

        if handle is not None:
            target = self.native_target(principal_id, handle)
            selected = None if target == OWN else target
            if selected is not None:
                self.authorize_ordubashy(actor)
            if browser_id is not None and (browser_id not in own() if target == OWN else browser_id != target):
                raise forbidden("Browser handle selectors cannot be changed")
            return selected
        if browser_id is None:
            return None
        if action != "acquire":
            raise DomainError("validation_error", "browser_id is accepted only on acquire; later calls use the returned handle")
        if body.get("protocol") != "handles":
            raise DomainError("validation_error", "Selecting a browser by id requires protocol=handles")
        self.authorize_ordubashy(actor)
        if browser_id in own():
            return None
        if browser_id in self.worker_browsers(principal_id):
            return browser_id
        registry = self.targets.registry()
        surface = registry["surfaces"].get(browser_id) if registry else None
        if browser_id not in DESKTOP_TARGETS or not surface or surface["kind"] != "browser":
            raise DomainError("not_found", "No such browser; list the available browsers first")
        return browser_id

    def worker(self, actor, action, body, *, handle=None):
        if action not in {"acquire", "status", "command", "checkpoint", "renew", "release", "artifact", "reconcile"}:
            raise DomainError("validation_error", "Unsupported browser action")
        if body.get("project_id") is not None:
            raise DomainError("validation_error", "browser_turn takes no project_id; projects have no browsers")
        if not actor.registration_id or not actor.credential_id:
            raise forbidden("Native MCP browser access requires a registered agent's configured browser")
        principal_id, browser_id = actor.principal.id, body.get("browser_id")
        selected = self.selected(actor, action, handle, body)
        browser_key = (DESKTOP_KEY if selected in DESKTOP_TARGETS else CONFIGURED) + (selected or principal_id)
        if body.get("browser_key") not in {None, browser_key}:
            raise forbidden("Native browser access is limited to this agent's configured target")
        if handle is None:
            try:
                consumer = "default" if body.get("consumer_id") is None else str(uuid.UUID(body["consumer_id"]))
            except (ValueError, TypeError, AttributeError):
                raise DomainError("validation_error", "consumer_id must be a UUID") from None
            handle = self.native_handle(principal_id, consumer, selected)
        if not self.names(handle):
            raise forbidden("Browser handle is unavailable for this caller")
        if action == "command":
            return self._native_command(actor, body, browser_key, handle)
        if action == "artifact":
            return self.read_artifact(principal_id, handle, body)
        if action != "acquire":
            return {"status": "released" if action == "release" else "owning"}
        self.acquire_target(actor, browser_key)
        return {"status": "owning", "handle": handle, **({} if browser_id is None else {"browser_id": browser_id})}

    @contextmanager
    def _managed_use(self, browser_key):
        if not browser_key.startswith(CONFIGURED):
            yield
            return
        with agent_browsers.command_use(self.runtime.paths, browser_key.removeprefix(CONFIGURED)):
            yield

    def read_artifact(self, owner_id, turn_id, body):
        handle, offset, limit = body.get("artifact_handle"), body.get("offset", 0), body.get("limit", 65_536)
        artifact, relative = self.artifact_path(owner_id, turn_id, handle)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 65_536:
            raise DomainError("validation_error", "Artifact offset and limit are bounded integers")
        size, mime_type = artifact.stat().st_size, mimetypes.guess_type(artifact.name)[0] or ""
        image = mime_type.startswith("image/")
        if size > ARTIFACT_LIMIT:
            raise DomainError("artifact_too_large", f"{'Image' if image else 'Text'} artifact exceeds the safe delivery limit")
        reply = {"artifact_handle": handle, "artifact_path": relative, "mime_type": mime_type if image else "text/plain", "size": size}
        if image:
            encoded = base64.b64encode(artifact.read_bytes()).decode("ascii")
            # The MCP transport takes _mcp_images out of the JSON and sends it as ImageContent.
            return {**reply, "encoding": "base64", "content_base64": encoded,
                    "_mcp_images": [{"data": encoded, "mime_type": mime_type}]}
        content = artifact.read_bytes().decode("utf-8", errors="replace")
        page = content[offset:offset + limit]
        end = offset + len(page)
        return {**reply, "offset": offset, "content": page, "next_offset": end if end < len(content) else None}

    def _artifact_root(self, assignment_id, turn_id):
        return self.runtime.paths.runtime / "browser-turns" / assignment_id / turn_id

    def artifact_state(self, workspace):
        root, state = workspace.resolve(), {}
        try:
            paths = sorted((path.relative_to(root).as_posix(), path) for path in root.rglob("*"))
        except OSError:
            return state
        for relative, path in paths:
            try:
                if not path.is_symlink() and path.is_file():
                    stat = path.stat()
                    state[relative] = (stat.st_size, stat.st_mtime_ns)
            except (OSError, ValueError):
                continue
        return state

    def _artifact_handles(self, workspace, assignment_id, turn_id, before):
        items = []
        for relative, state in self.artifact_state(workspace).items():
            name = relative.rsplit("/", 1)[-1]
            if (name not in {"command.lock", "agent-browser.json"} and not name.endswith(".meta.json")
                    and before.get(relative) != state and state[0] <= ARTIFACT_LIMIT):
                items.append({"artifact_handle": f"browser-artifact:{assignment_id}:{turn_id}:{relative}", "artifact_path": relative,
                              "mime_type": mimetypes.guess_type(name)[0] or "application/octet-stream", "size": state[0]})
        return items[:64]

    def artifact_path(self, assignment_id, turn_id, handle):
        prefix = f"browser-artifact:{assignment_id}:{turn_id}:"
        if not isinstance(handle, str) or not handle.startswith(prefix):
            raise forbidden("Artifact handle is not bound to this browser turn")
        relative = handle.removeprefix(prefix)
        if not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise forbidden("Artifact handle is outside the assignment browser workspace")
        root = self._artifact_root(assignment_id, turn_id).resolve()
        artifact = (root / relative).resolve()
        if not artifact.is_relative_to(root) or not artifact.is_file():
            raise DomainError("not_found", "Browser artifact does not exist")
        return artifact, relative

    def _worker_target(self, browser_key, parent_principal_id):
        if browser_key.startswith(DESKTOP_KEY):
            return self.targets.desktop_target(browser_key, self.runtime_directory())
        if not browser_key.startswith(CONFIGURED):
            raise forbidden("Browser target is not an approved configured target")
        with self.runtime.database.read() as uow:
            profile = uow.connection.execute("SELECT 1 FROM agent_profiles WHERE agent_id=?", (parent_principal_id,)).fetchone()
        if profile is None:
            raise DomainError("operation_unavailable", "The configured browser workspace is unavailable")

        def instruction(name):
            return self.runtime.resolver.require_agentic_view().runtime_instructions().render(name)

        workspace = agent_workspace_of(self.runtime.paths, parent_principal_id)
        try:
            endpoint, executable = browser.load_target(workspace)
        except browser.BrowserNotConfigured:
            if not managed_chrome.chrome_available(self.runtime.paths.runtime):
                raise DomainError("google_chrome_needed", managed_chrome.GOOGLE_CHROME_NEEDED_FOR_AGENT) from None
            raise DomainError("browser_not_configured", instruction('browser-worker-unconfigured')) from None
        except browser.BrowserError as exc:
            raise DomainError("browser_configuration_invalid",
                              f"Your configured browser is unusable ({exc}" + instruction('browser-worker-repair')) from None
        return {"cdp_endpoint": endpoint, "generation": "configured", "instance": browser_key,
                "runtime_dir": str(browser.runtime_directory(executable)), "browser_key": browser_key,
                "shared": self._shared_target(parent_principal_id, workspace, endpoint)}

    def _shared_target(self, agent_id, workspace, endpoint):
        paths = self.runtime.paths
        chosen, marked = agent_browsers.uses_shared(paths, agent_id), browser.target_shared(workspace)
        expected = agent_browsers.shared_target(paths) if chosen else None
        if chosen != marked or (chosen and (expected is None or expected["cdp_endpoint"] != endpoint)):
            raise DomainError("browser_configuration_invalid", "Your browser target file does not match your saved browser "
                              "record, so no browser was used. Ordubashy repairs it with agent_browser_manage (action repair).")
        return chosen
