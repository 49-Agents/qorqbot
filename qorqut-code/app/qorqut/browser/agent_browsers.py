from contextlib import contextmanager, nullcontext, suppress
import hashlib, json, os, re, stat, subprocess, sys, time
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from qorqut import native_paths
from qorqut.bootstrap import browser
from qorqut.bootstrap.client import path_has_symlink, write_json_private
from qorqut.composition.locations import agent_workspace_of
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.storage import safe_io
from qorqut_system import locks, places, platform, private_files, processes
from qorqut_system.errors import UnsupportedSystem

from . import idle_tabs, managed_chrome
from .agent_supervisor import options_mark, port_free, record_valid
from .control import owns_listener, process_identity

ACTIONS = ("status", "ensure", "repair", "restart", "stop")
# Stands where an agent's ID would; as a version 5 UUID it is no agent's.
SHARED_ID = "da69c2a4-cd9c-5aa7-9a94-176338b13618"
MEMBERSHIP_FILE = "shared.json"
TARGET_FILE = ".qorqut/browser.json"
PORTS = range(20400, 21400)
CHROME = "/usr/bin/google-chrome-stable"
DEPLOYMENT_DIRECTORIES = (Path("/etc/qorqut-browser-desktops"),)
UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.@-]{0,150}\.service")
KEY = re.compile(r"[\x21-\x7e]{1,200}")
STOP_REQUEST_FILE = "stop-requested.json"
UNIT_RUNNING = {"active", "activating", "reloading"}


def state_root(paths):
    return paths.runtime / "agent-browsers"


def agent_state(paths, agent_id):
    return state_root(paths) / agent_id


def shared_workspace(paths):
    return agent_state(paths, SHARED_ID) / "workspace"


def membership(agent_id):
    return {"schema_version": 1, "agent_id": agent_id, "browser": "shared"}


def uses_shared(paths, agent_id):
    """Raises on a damaged record: it must not read as "not connected" and send commands elsewhere."""
    record = agent_state(paths, agent_id) / MEMBERSHIP_FILE
    if path_has_symlink(record):
        raise DomainError("browser_metadata_invalid", "The agent's browser record crosses a symbolic link; nothing was changed")
    if not record.exists():
        return False
    if _read_json(record) != membership(agent_id):
        raise DomainError("browser_metadata_invalid", "The agent's saved browser record is invalid; nothing was changed. "
                          "Ordubashy replaces it with agent_browser_manage (action repair).")
    return True


def own_record(directory, agent_id):
    meta = _read_json(directory / "meta.json")
    return meta if meta is not None and meta_valid(meta, agent_id, directory) else None


def shared_target(paths):
    meta = own_record(agent_state(paths, SHARED_ID), SHARED_ID)
    return meta and {**meta["target"]["content"], "shared": True}


def _private_directory(path):
    if path_has_symlink(path):
        raise DomainError("invalid_configuration", "Browser state paths cannot follow symlinks")
    private_files.make_folder_path(path, mode=0o700, parents=True)
    info = private_files.stat_folder(path)
    if not stat.S_ISDIR(info.st_mode) or not private_files.is_mine(info) or not private_files.is_private(info):
        raise DomainError("invalid_configuration", "Browser state directory is not private to the application user")
    return path


@contextmanager
def held_lock(path, code, message, *, retryable=True, exclusive=True, wait=0, sleep=time.sleep):
    deadline = time.monotonic() + wait
    held = locks.open_lock(path.parent, path.name)
    try:
        while True:
            try:
                held.acquire(exclusive=exclusive, wait=False)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DomainError(code, message, retryable=retryable) from None
            sleep(0.05)
        yield
    finally:
        held.close()


def management_lock(paths, name, message, **options):
    locks = _private_directory(_private_directory(state_root(paths)) / "locks")
    return held_lock(locks / name, "browser_management_busy", message, **options)


def lock_free(path):
    """Never creates the lock's file."""
    try:
        held = locks.open_lock(path.parent, path.name, create=False)
    except FileNotFoundError:
        return True
    try:
        held.acquire(wait=False)
        return True
    except BlockingIOError:
        return False
    finally:
        held.close()


@contextmanager
def command_use(paths, agent_id):
    directory = agent_state(paths, agent_id)
    if not directory.is_dir():
        yield
        return
    shared = uses_shared(paths, agent_id)
    owner = SHARED_ID if shared else agent_id
    with held_lock(_private_directory(state_root(paths) / "locks") / f"{owner}.use", "browser_maintenance",
                   "The browser is being restarted or stopped; retry shortly", exclusive=False):
        directory = agent_state(paths, owner)
        meta = own_record(directory, owner)
        # An agent not connected yet may still have a Chrome of its own from an earlier version.
        if (meta or shared) and not (meta and supervisor_state(directory, meta)["state"] == "ready"):
            subject, advice = (("The Shared", "Ordubashy repairs it with agent_browser_manage (action repair).") if shared else
                               ("Your", "Tell Ordubashy; he can repair it with agent_browser_manage."))
            raise DomainError("browser_not_ready", f"{subject} browser is not running as its supervised process (it stopped, or "
                              f"another process holds its port). {advice}")
        yield


def _read_json(path, limit=16384):
    try:
        value = json.loads(safe_io.read_bytes(path, limit=limit, private=True))
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def alive(pid, identity):
    try:
        return process_identity(pid) == identity and not processes.is_zombie(pid)
    except (OSError, ValueError, IndexError, TypeError):
        return False


def cdp_healthy(endpoint, timeout=3):
    # HTTPConnection and not urllib: its opener loads the CA store on every status poll.
    connection = None
    try:
        target = urlsplit(endpoint)
        if (target.scheme != 'http' or target.hostname not in {'127.0.0.1', '::1', 'localhost'}
                or target.username or target.password or target.path not in {'', '/'}
                or target.query or target.fragment or not target.port):
            return False
        connection = HTTPConnection(target.hostname, target.port, timeout=timeout)
        connection.request('GET', '/json/version')
        with connection.getresponse() as response:
            if response.status != 200:
                return False
            body = response.read(65537)
            return len(body) <= 65536 and bool(json.loads(body).get('webSocketDebuggerUrl'))
    except (OSError, ValueError, AttributeError, HTTPException):
        return False
    finally:
        if connection is not None:
            connection.close()


def target_content(endpoint, runtime_dir):
    return {"schema_version": 1, "cdp_endpoint": endpoint, "runtime_dir": runtime_dir}


def bound(text):
    return text if len(text) <= 300 else text[:299] + "…"


def unit_name(root, agent_id):
    return f"qorqut-agent-browser-{hashlib.sha256(str(root).encode()).hexdigest()[:12]}-{agent_id}.service"


def meta_valid(meta, agent_id, directory):
    try:
        target, unit = meta["target"], meta["managed"]["unit"]
        return (record_valid(meta, agent_id, directory) and isinstance(target["workspace"], str)
                and set(target["content"]) == {"schema_version", "cdp_endpoint", "runtime_dir"}
                and unit == unit_name(directory.parent, agent_id) and bool(UNIT.fullmatch(unit)))
    except (KeyError, TypeError):
        return False


def supervisor_state(directory, meta):
    """``state`` is stopped, starting, unverified, or ready while every recorded identity and the listener match."""
    if lock_free(directory / "supervisor.lock"):
        return {"state": "stopped", "held": False}
    ready, found = _read_json(directory / "ready.json"), {"state": "unverified", "held": True}
    if ready is None or ready.get("agent_id") != meta["agent_id"]:
        return found
    port = meta["managed"]["port"]
    try:
        if ready.get("port") == port and alive(ready["supervisor_pid"], ready["supervisor_identity"]):
            supervisor = {"pid": ready["supervisor_pid"], "identity": ready["supervisor_identity"]}
            if ready.get("state") == "starting":
                return {**found, "state": "starting", **supervisor}
            chrome = {"chrome_pid": ready["chrome_pid"], "chrome_identity": ready["chrome_identity"]}
            if (ready.get("state") == "ready" and alive(*chrome.values())
                    and owns_listener(ready["chrome_pid"], port, "127.0.0.1")):
                return {**found, "state": "ready", **supervisor, **chrome}
    except (KeyError, TypeError, OSError, ValueError):
        pass
    return found


def restart_due(directory, now=None):
    """Whether the running browser in ``directory`` was started with other options than this version's and can be restarted
    unnoticed: no agent used a tab and the owner watched none within the limit after which an idle tab is unloaded."""
    if (_read_json(directory / "ready.json") or {}).get("options") == options_mark():
        return False
    now = time.time() if now is None else now
    return not idle_tabs.recent_uses(now) and not idle_tabs.recent_watches(now, directory / idle_tabs.WATCHED)


class SystemctlAdapter:
    def __init__(self, runner=subprocess.run):
        self.runner = runner

    @contextmanager
    def service_manager(self):
        if platform.family() != "linux":
            raise DomainError("browser_service_unavailable", "Systemd browser services are supported only on Linux; "
                              "this platform uses a detached supervisor")
        try:
            yield
        except (OSError, subprocess.SubprocessError) as exc:
            raise DomainError("browser_service_unavailable",
                              f"{places.SYSTEMCTL_NAME} could not be run: {type(exc).__name__}") from exc

    def state(self, unit):
        with self.service_manager():
            try:
                return places.session_host_state(unit, runner=self.runner)
            except UnsupportedSystem:
                raise DomainError("browser_service_unavailable", "The application user's systemd manager is not reachable, so "
                                  "the browser supervisor cannot be started outside the application (enable lingering for "
                                  "that user and check its user manager)") from None

    def start(self, unit, command, *, working_directory, stop_timeout, environment):
        with self.service_manager():
            return places.run_session_host(unit=unit, description="Qorqut agent browser supervisor",
                                            working_directory=working_directory, stop_timeout=stop_timeout,
                                            command=command, environment=environment, runner=self.runner)

    def stop(self, unit):
        with self.service_manager():
            return places.stop_session_host(unit, runner=self.runner)


def outside_private_mounts(path, table=None, same=os.path.samefile):
    """The path by which the user's service manager and Chrome, outside this process's bind mounts, reach the same file."""
    return places.outside_private_mounts(path, table, same)


def supervisor_environment(outside=lambda path: path):
    import qorqut
    package = outside(Path(qorqut.__file__).resolve().parent.parent)
    return {"PYTHONPATH": os.pathsep.join(filter(None, [str(package), os.environ.get("PYTHONPATH", "")])),
            idle_tabs.SESSIONS: os.pathsep.join(str(outside(place)) for place in idle_tabs.session_directories())}


class UserUnitLauncher:
    def __init__(self, runner=subprocess.run, sleep=time.sleep):
        self.adapter, self.sleep = SystemctlAdapter(runner), sleep

    @staticmethod
    def check(unit):
        if not UNIT.fullmatch(unit):
            raise DomainError("browser_binding_invalid", "The supervisor service identity is invalid")

    def state(self, unit):
        self.check(unit)
        return self.adapter.state(unit)

    def active(self, unit):
        return self.state(unit) in UNIT_RUNNING

    def start(self, unit, directory):
        for _ in range(50):
            state = self.state(unit)
            if state != "deactivating":
                break
            self.sleep(0.2)
        if state in UNIT_RUNNING:
            return False
        outside = outside_private_mounts(directory)
        environment = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(outside), "PYTHONDONTWRITEBYTECODE": "1",
                       **supervisor_environment(outside_private_mounts)}
        done = self.adapter.start(unit, [str(outside_private_mounts(sys.executable)), "-m", "qorqut.browser.agent_supervisor",
                                         "--state", str(outside),
                                         *(["--recorded-state", str(directory)] if outside != Path(directory) else [])],
                                  working_directory=outside, stop_timeout=30, environment=environment)
        if done.returncode != 0:
            if self.active(unit):  # raced with another start of the same unit
                return False
            raise DomainError("browser_service_unavailable", bound(
                f"{places.SYSTEMD_RUN_NAME} could not start the browser supervisor: "
                + (done.stderr.strip().splitlines() or ["no detail"])[0]))
        return True

    def stop(self, unit):
        self.check(unit)
        self.adapter.stop(unit)


def permanent_agents(connection, active_global):
    """``(agent ID, name, role ID)``, Ordubashy first."""
    from qorqut.agents.roles import ORDUBASHY_ROLE, SESSION_ROLE
    found = []
    for row in connection.execute(
            "SELECT a.agent_id,p.display_name FROM agent_profiles a JOIN principals p ON p.id=a.agent_id "
            "WHERE a.status='active' AND p.active=1 ORDER BY a.agent_id").fetchall():
        data = active_global(connection, row["agent_id"])
        if data and data["role"]["id"] in {ORDUBASHY_ROLE, SESSION_ROLE}:
            found.append((row["agent_id"], row["display_name"], data["role"]["id"]))
    return sorted(found, key=lambda agent: (agent[2] != ORDUBASHY_ROLE, agent[1]))


def executable(path):
    return Path(path).is_file() and os.access(path, os.X_OK)


class AgentBrowserManager:
    def __init__(self, runtime, *, launcher=None, probe=None, chrome=CHROME, ports=PORTS, runtime_directory=None,
                 deployments=DEPLOYMENT_DIRECTORIES, start_timeout=45, stop_timeout=20, health_timeout=60, sleep=time.sleep):
        self.runtime, self.probe = runtime, probe or cdp_healthy
        native, folder, mac = native_paths.root(), native_paths.folder_root(), platform.family() == 'mac'
        if native is not None or folder is not None or mac:
            if chrome == CHROME:
                chrome = (native_paths.executable("chrome") if native is not None else
                          native_paths.installed_chrome() or (native_paths.MAC_CHROME if mac else CHROME))
            if deployments == DEPLOYMENT_DIRECTORIES:
                deployments = (runtime.paths.instance_root / "config/browser-desktops",)
            if launcher is None:
                from .native_launcher import NativeLauncher
                launcher = NativeLauncher(state_root(runtime.paths))
        self.chrome, self.ports, self.deployments = chrome, ports, deployments
        self.runtime_directory = runtime_directory or (lambda: runtime.browser_access.runtime_directory())
        self.start_timeout, self.stop_timeout, self.health_timeout, self.sleep = start_timeout, stop_timeout, health_timeout, sleep
        self.launcher = launcher or UserUnitLauncher(sleep=sleep)

    @property
    def paths(self):
        return self.runtime.paths

    _supervisor = staticmethod(supervisor_state)

    def manage(self, principal_id, arguments, idempotency_key=None, *, owner_control=False):
        action = arguments.get("action")
        if action not in ACTIONS:
            raise DomainError("validation_error", "Unsupported browser management action")
        if action != "status" and not (isinstance(idempotency_key, str) and KEY.fullmatch(idempotency_key)):
            raise DomainError("validation_error", "Mutating browser management needs a bounded idempotency_key")
        admission = self.runtime.application.writer_admission
        with admission.writer() if admission is not None and action != "status" else nullcontext():
            self.runtime.require_authority()
            agents = self._authorize(principal_id, owner_control=owner_control)
            if action == "status":
                return self._result("status", self.snapshot(), agents, changed=False)
            with management_lock(self.paths, f"{SHARED_ID}.lifecycle", "Another browser management action is in progress"):
                agents = self._authorize(principal_id, owner_control=owner_control)
                return self.mutate(action, agents, idempotency_key)

    def _authorize(self, principal_id, *, owner_control=False):
        from qorqut.agents.global_scope import active_global
        from qorqut.agents.roles import ORDUBASHY_ROLE
        from qorqut.management.identity import configured_ordubashy, is_active_installation_owner
        from .operations import AGENT_BROWSER_MANAGE
        application = self.runtime.application
        with self.runtime.database.read() as uow:
            context = application.policy.context_for(principal_id, project_id=None, review_project_id=None, uow=uow)
            if owner_control:
                if not is_active_installation_owner(uow, context.principal_id, context.principal_kind):
                    raise DomainError("forbidden", "Only the installation owner can set up the agent browser")
            else:
                application.authorize(context, self.runtime.registry.get(AGENT_BROWSER_MANAGE), [], uow, namespace="global")
                if context.principal_kind != "agent" or context.principal_id != configured_ordubashy(uow):
                    raise DomainError("forbidden", "Only the installation owner or Ordubashy can manage the browser")
            return [SimpleNamespace(agent_id=agent_id, name=name, lead=role == ORDUBASHY_ROLE,
                                    workspace=agent_workspace_of(self.paths, agent_id))
                    for agent_id, name, role in permanent_agents(uow.connection, active_global)]

    def snapshot(self, *, mutating=False):
        s = SimpleNamespace(directory=agent_state(self.paths, SHARED_ID), workspace=shared_workspace(self.paths),
                            target_error=None, meta=None, meta_error=None, running=False, healthy=False, foreign=False,
                            busy=None, conflict=None)
        target = None
        if path_has_symlink(s.workspace / TARGET_FILE):
            s.target_error = "The browser target path crosses a symbolic link."
        else:
            try:
                target = target_content(*browser.read_target(s.workspace))
            except browser.BrowserNotConfigured:
                pass
            except browser.BrowserError as exc:
                s.target_error = bound(str(exc)) or "Invalid browser target."
        s.target_state = "invalid" if s.target_error else "valid" if target else "absent"
        if path_has_symlink(s.directory):
            s.meta_error = "The browser state path crosses a symbolic link."
        elif s.directory.is_dir():
            s.meta = own_record(s.directory, SHARED_ID)
            if s.meta is None and any((s.directory / name).exists() for name in ("meta.json", "ready.json")):
                s.meta_error = "The saved browser ownership record is missing or invalid."
        if s.meta is not None:
            recorded = s.meta["target"]["content"]
            if target and target != recorded:
                s.conflict = "The browser target file differs from the saved ownership record."
            s.running = self._supervisor(s.directory, s.meta)["state"] == "ready"
            # Whatever else answers on the port is foreign: neither adopted nor healthy.
            answered = self.probe(recorded["cdp_endpoint"])
            s.healthy, s.foreign = answered and s.running, answered and not s.running
        if not mutating and s.directory.is_dir() and not s.meta_error:  # a running action holds these locks itself
            for kind, text in (("use", "a browser command is running"), ("lifecycle", "a management action is in progress")):
                if not s.busy and not lock_free(self.lock_file(kind)):
                    s.busy = text
        return s

    def lock_file(self, kind, owner=SHARED_ID):
        return state_root(self.paths) / "locks" / f"{owner}.{kind}"

    @staticmethod
    def state_of(s, capable=True):
        if s.conflict:
            return "conflict"
        if s.busy:
            return "busy"
        if s.target_state == "invalid" or s.meta_error:
            return "invalid"
        if s.target_state == "valid" and (s.healthy or s.meta is not None):
            return "healthy" if s.healthy else "stopped"
        if s.meta is not None:
            return "target_missing"
        return "missing" if capable else "unsupported"

    def _new_chrome(self):
        return self.chrome if managed_chrome.external_choice() else managed_chrome.google_chrome()

    def _capable(self):
        chrome = self._new_chrome()
        if chrome is None or not executable(chrome):
            return False
        try:
            browser.runtime_executable(self.runtime_directory())
        except browser.BrowserError:
            return False
        return True

    def _advice(self, s, state):
        if state == "unsupported" and self._new_chrome() is None:
            return managed_chrome.GOOGLE_CHROME_NEEDED_FOR_AGENT
        if state == "stopped" and s.foreign:
            return ("Another process answers on the browser's reserved port; it is not the owned browser and was not "
                    "adopted or stopped. repair starts the owned browser only if the port is free.")
        if state == "busy":
            return f"Retry shortly: {s.busy}."
        return {
            "healthy": "Ready.",
            "missing": "The browser is not set up. Use action=ensure to create it.",
            "unsupported": "This host cannot create the browser yet (Chrome or the pinned browser runtime is missing).",
            "target_missing": "The saved target file is missing. Use action=repair to restore it and start the browser.",
            "stopped": "The browser is not responding. Use action=repair (or ensure) to start it.",
        }.get(state) or bound((s.conflict or s.target_error or s.meta_error or "Not usable.") + " Use action=repair to set it "
                               "right; the profile and its sign-ins are kept.")

    def connection_of(self, agent):
        """``(connected, code, problem)``; the last two say why ``connect`` cannot help."""
        if path_has_symlink(agent.workspace) or not agent.workspace.is_dir():
            return False, "browser_workspace_unavailable", ("This agent's folder isn't ready yet. Send the agent a message in "
                                                            "Chat once; it is connected then.")
        record, target_file = agent_state(self.paths, agent.agent_id) / MEMBERSHIP_FILE, agent.workspace / TARGET_FILE
        if path_has_symlink(record) or self.unsafe_target(target_file):
            return False, "browser_configuration_invalid", ("This agent's browser files cross a symbolic link or are not "
                                                            "regular files, so nothing is written through them.")
        connected = False
        if _read_json(record) == membership(agent.agent_id):
            expected = shared_target(self.paths)
            with suppress(browser.BrowserError):
                found = target_content(*browser.read_target(agent.workspace))
                connected = (expected is not None and browser.target_shared(agent.workspace)
                             and {**found, "shared": True} == expected)
        return connected, None, None

    @staticmethod
    def unsafe_target(target_file):
        folder = target_file.parent
        return path_has_symlink(target_file) or folder.exists() and not folder.is_dir()

    def _result(self, action, s, agents, *, changed, verified=None, note=None, replayed=False, problems=None):
        state = self.state_of(s, self._capable() if s.target_state == "absent" and s.meta is None else True)
        report, waiting = [], []
        for agent in agents:
            connected, _, problem = self.connection_of(agent)
            problem = None if connected else (problems or {}).get(agent.agent_id) or problem
            report.append({"agent_id": agent.agent_id, "name": agent.name, "connected": connected,
                           **({"problem": bound(problem)} if problem else {})})
            if not connected and not problem:
                waiting.append(agent.name)
        if state == "healthy" and waiting:
            state = "target_missing"
            note = note or "Not connected to the browser yet: " + ", ".join(waiting) + ". Use action=ensure to connect them."
        result = {"action": action, "changed": changed, "state": state, "browser": "shared", "profile_preserved": True,
                  "diagnostic": bound(note or self._advice(s, state)), "agents": report}
        if verified is not None:
            result["verified"] = {"cdp_health": verified}
        if s.meta_error:
            result["metadata_error"] = s.meta_error
        if replayed:
            result["replayed"] = True
        if (s.directory / STOP_REQUEST_FILE).exists():
            result["stop_requested"] = True
        if action == "status" and state == "healthy" and restart_due(s.directory):
            result["restart_due"] = True      # automatic setup does it (``setup.ensure_all``)
        return result

    def settled(self, directory, meta, effect):
        for _ in range(10):
            state = self._supervisor(directory, meta)
            if state["state"] != "unverified":
                return state
            self.sleep(0.2)
        raise DomainError("browser_state_unverified", "A process holds this browser's lock but its identity cannot be "
                          f"verified; nothing was {effect}")

    def _start_managed(self, ctx, s):
        # ctx.effect is set before anything outside this process changes.
        directory, managed = s.directory, s.meta["managed"]
        state, chrome, unit = self.settled(directory, s.meta, "started or stopped")["state"], managed["chrome"], managed["unit"]
        if state == "ready":
            return False
        if not executable(chrome):
            missing = f"This browser's Chrome is missing at {chrome}. "
            if managed_chrome.is_own(chrome, self.paths.runtime):
                raise DomainError("browser_capability_missing", missing + "Qorqbot's own Chrome is downloaded again by itself")
            # Never moved to another Chrome: an older one can lose the sign-ins of a profile a newer one has opened.
            raise DomainError("browser_chrome_missing", missing + "It has to be installed there again; the browser keeps its "
                              "profile and sign-ins meanwhile")
        if state != "starting" and not self.launcher.active(unit):
            if not port_free(managed["port"]):
                raise DomainError("browser_port_conflict", "The reserved CDP port is occupied by another process; it was not "
                                  "adopted or stopped and no other port was assigned")
            ctx.effect = True
            (directory / "ready.json").unlink(missing_ok=True)  # may hold an earlier supervisor's failure
            self.launcher.start(unit, directory)
        ctx.effect = True
        self.await_ready(directory, s.meta, unit)
        return True

    def await_ready(self, directory, meta, unit):
        now = time.monotonic()
        deadline, next_check = now + self.start_timeout, now + 1
        while time.monotonic() < deadline:
            if self._supervisor(directory, meta)["state"] == "ready":
                return
            ready = _read_json(directory / "ready.json") or {}
            if ready.get("state") == "failed":
                raise DomainError("browser_start_failed", bound(f"The browser did not start: {ready.get('detail')}"))
            if time.monotonic() >= next_check:
                next_check = time.monotonic() + 1
                if not self.launcher.active(unit) and self._supervisor(directory, meta)["state"] != "ready":
                    raise DomainError("browser_start_failed", "The browser supervisor service exited before the browser was "
                                      "ready; nothing was adopted")
            self.sleep(0.2)
        raise DomainError("browser_not_ready", "The browser did not become ready in time; repeating ensure waits for the same "
                          "start and never launches a second browser", retryable=True)

    def _stop_managed(self, ctx, s):
        lock = s.directory / "supervisor.lock"
        state = self.settled(s.directory, s.meta, "stopped")
        if state["state"] == "stopped":
            return False
        ctx.effect = True
        pid, identity = state["pid"], state["identity"]
        if alive(pid, identity):
            processes.terminate_pid(pid)
        deadline = time.monotonic() + self.stop_timeout
        while time.monotonic() < deadline:
            if lock_free(lock) and not alive(pid, identity):
                return True
            self.sleep(0.2)
        if alive(pid, identity):
            processes.kill_pid(pid)
        if state.get("chrome_pid") and alive(state["chrome_pid"], state["chrome_identity"]):
            processes.kill_process_group(state["chrome_pid"])
        with suppress(DomainError):
            self.launcher.stop(s.meta["managed"]["unit"])
        self.sleep(0.5)
        if not lock_free(lock):
            raise DomainError("browser_stop_timeout", "The owned browser did not stop in time")
        return True

    def mutate(self, action, agents, key):
        _private_directory(_private_directory(agent_state(self.paths, SHARED_ID)) / "workspace")
        receipts = agent_state(self.paths, SHARED_ID) / "receipts.json"

        def entries():
            found = (_read_json(receipts, 65536) or {}).get("entries")
            return found if isinstance(found, list) else []

        def save(state, result=None):
            entry = {"key": key, "action": action, "state": state, "at": utc_now(), **({"result": result} if result else {})}
            kept = [entry for entry in entries() if entry.get("key") != key]
            write_json_private(receipts, {"entries": [*kept, entry][-32:]})

        earlier = next((entry for entry in entries() if entry.get("key") == key), None)
        if earlier is not None:
            if earlier["action"] != action:
                raise DomainError("idempotency_conflict", "This idempotency_key was already used for a different action")
            if earlier["state"] == "completed":
                return {**earlier["result"], "replayed": True}
            if earlier["state"] in {"started", "uncertain"} and action != "ensure":
                save("uncertain")
                return self._result(action, self.snapshot(mutating=True), agents, changed=False, replayed=True,
                                    note="An earlier attempt with this key did not report completion, so it was not repeated. "
                                         "The current state is shown; inspect it and use a new idempotency_key to act again.") | {
                    "outcome": "uncertain"}
        ctx = SimpleNamespace(effect=False)
        save("started")
        try:
            verify = action != "stop"
            changed = self._apply(ctx, action, self.snapshot(mutating=True))
            after, problems = self.verified_snapshot(changed, verify=verify), {}
            for agent in agents if verify else ():
                try:
                    changed = self.connect(ctx, agent) or changed
                except DomainError as exc:
                    problems[agent.agent_id] = str(exc)
            result = self._result(action, after, agents, changed=changed, verified=after.healthy if verify else None,
                                  problems=problems)
        except Exception:
            save("uncertain" if ctx.effect else "failed")
            raise
        save("completed", result)
        return result

    def _apply(self, ctx, action, s):
        if action == "repair":
            s = self.mend(ctx, s)
        if s.meta_error:
            raise DomainError("browser_metadata_invalid", s.meta_error + " Nothing was changed. Use action=repair: it sets the "
                              "browser up again and keeps its profile and sign-ins.")
        if s.conflict:
            raise DomainError("browser_target_conflict", s.conflict + " Nothing was overwritten. Use action=repair to write it again.")
        if s.target_state == "invalid":
            raise DomainError("browser_configuration_invalid", (s.target_error or "Invalid browser target.") +
                              " The file was not overwritten. Use action=repair to write it again.")
        asked = action in {"restart", "stop"}
        if s.meta is None:
            if asked:
                raise DomainError("browser_not_configured", f"There is no browser to {action}. Use action=ensure.")
            return self.create(ctx, s)
        stop, changed = asked or action == "repair" and s.running and not s.healthy, False
        with self._exclusive_use() if stop else nullcontext():
            if stop:
                changed = self._stop_managed(ctx, s) or not asked
            if action != "stop":
                changed = self._start_managed(ctx, s) or changed
                if s.target_state == "absent":
                    changed = self.publish_target(s.meta)
            marker = s.directory / STOP_REQUEST_FILE
            if action == "stop":
                write_json_private(marker, {"at": utc_now()})
            else:
                marker.unlink(missing_ok=True)
        return changed

    def mend(self, ctx, s):
        target_file = s.workspace / TARGET_FILE
        if s.meta_error and not path_has_symlink(s.directory):
            if not lock_free(s.directory / "supervisor.lock"):
                raise DomainError("browser_state_unverified", "A browser process is running but its ownership record cannot be "
                                  "read, so it was not stopped or replaced. It ends when this computer restarts; repair then.")
            stale = [path for path in (s.directory / "meta.json", s.directory / "ready.json", target_file)
                     if not path_has_symlink(path)]
        elif s.meta is not None and (s.conflict or s.target_state == "invalid") and not path_has_symlink(target_file):
            stale = [target_file]
        else:
            return s
        ctx.effect = True
        for path in stale:
            path.unlink(missing_ok=True)
        return self.snapshot(mutating=True)

    def _exclusive_use(self, owner=SHARED_ID):
        return held_lock(self.lock_file("use", owner), "browser_in_use",
                         "A browser command is running in the browser; retry when it finishes")

    def create(self, ctx, s):
        try:
            runtime_dir = self.runtime_directory()
            browser.runtime_executable(runtime_dir)
        except browser.BrowserError as exc:
            raise DomainError("browser_capability_missing", bound(f"The browser command is unavailable: {exc}")) from None
        chrome = self._new_chrome()
        if chrome is None:
            raise DomainError("google_chrome_needed", managed_chrome.GOOGLE_CHROME_NEEDED_FOR_AGENT)
        if not (Path(chrome).is_absolute() and executable(chrome)):
            raise DomainError("browser_capability_missing", f"The Chrome this installation is set to use is missing at {chrome}")
        with management_lock(self.paths, "allocation.lock", "Another browser port allocation is in progress",
                              wait=5, sleep=self.sleep):
            port = self.choose_port()
            content = target_content(f"http://127.0.0.1:{port}", runtime_dir)
            meta = {"schema_version": 1, "agent_id": SHARED_ID, "mode": "managed", "created_at": utc_now(),
                    "target": {"workspace": str(s.workspace), "content": content,
                               "sha256": hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()},
                    "managed": {"port": port, "profile": str(s.directory / "profile"), "chrome": chrome,
                                "unit": unit_name(s.directory.parent, SHARED_ID)}}
            _private_directory(_private_directory(s.directory) / "profile")
            write_json_private(s.directory / "meta.json", meta)
        ctx.effect = True
        self._start_managed(ctx, self.snapshot(mutating=True))
        return self.publish_target(meta)

    def publish_target(self, meta):
        target_file = shared_workspace(self.paths) / TARGET_FILE
        if self.unsafe_target(target_file):
            raise DomainError("browser_configuration_invalid", "The browser's own target path is unsafe; nothing was written")
        write_json_private(target_file, meta["target"]["content"])
        return True

    def verified_snapshot(self, changed, *, verify):
        deadline = time.monotonic() + (self.health_timeout if changed else 0)
        while True:
            after = self.snapshot(mutating=True)
            if not verify or (after.healthy and after.target_state == "valid"):
                return after
            if time.monotonic() >= deadline:
                raise DomainError("browser_not_ready", "The browser did not pass the ownership and CDP health check; it is not "
                                  "reported ready. Use action=repair, or inspect the state with action=status.", retryable=True,
                                  details={"state": self.state_of(after)})
            self.sleep(0.5)

    def connect(self, ctx, agent):
        connected, code, problem = self.connection_of(agent)
        if connected:
            return False
        if problem:
            raise DomainError(code, problem)
        expected = shared_target(self.paths)
        if expected is None:
            raise DomainError("browser_not_ready", "The Shared browser has no ownership record; nothing was written")
        directory = agent_state(self.paths, agent.agent_id)
        own = None if path_has_symlink(directory) else own_record(directory, agent.agent_id)
        if own is not None:  # a Chrome an earlier version started for this agent alone; its profile stays
            with self._exclusive_use(agent.agent_id):
                self._stop_managed(ctx, SimpleNamespace(meta=own, directory=directory))
        ctx.effect = True
        _private_directory(directory)
        write_json_private(directory / MEMBERSHIP_FILE, membership(agent.agent_id))
        write_json_private(agent.workspace / TARGET_FILE, expected)
        return True

    def choose_port(self):
        used = set()

        def reserve(endpoint):
            used.add(int(endpoint.rsplit(":", 1)[1]))

        for meta_file in state_root(self.paths).glob("*/meta.json"):
            meta = _read_json(meta_file)
            with suppress(KeyError, TypeError, ValueError, IndexError):
                reserve(meta["target"]["content"]["cdp_endpoint"])
                if meta["agent_id"] == SHARED_ID and meta["mode"] == "managed":
                    return meta["managed"]["port"]
        with self.runtime.database.read() as uow:
            profiles = uow.connection.execute(
                "SELECT agent_id FROM agent_profiles").fetchall()
        for row in profiles:
            with suppress(browser.BrowserError, ValueError, OSError, IndexError):
                reserve(browser.read_target(agent_workspace_of(self.paths, row["agent_id"]))[0])
        for directory in self.deployments:
            files = []
            with suppress(OSError):
                files = sorted(directory.glob("*.json"))[:64]
            for file in files:
                with suppress(OSError, ValueError):
                    used.update(cdp_ports(json.loads(file.read_bytes()[:65536])))
        for port in self.ports:
            if port not in used and port_free(port):
                return port
        raise DomainError("browser_capability_missing", "No free port remains in the reserved agent browser range")


def cdp_ports(value):
    if isinstance(value, dict):
        if type(value.get("cdp_port")) is int:
            yield value["cdp_port"]
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from cdp_ports(item)
