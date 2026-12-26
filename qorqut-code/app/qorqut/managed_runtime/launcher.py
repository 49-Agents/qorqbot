from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from qorqut_system import places, platform, private_files, processes
from qorqut_system.errors import UnsupportedSystem

from . import state as layout
from .client import HostClient, HostUnavailable

UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.@-]{0,150}\.service")
START_TIMEOUT = 45.0
NEGATIVE_CACHE_SECONDS = 4.0
NEUTRAL_DIRECTORY = "/"

# What a host inherits. Proxy URLs may carry a password, so a unit gets them through launch.json, never in its argv.
_INHERITED = ("HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "SHELL", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
              "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "SSL_CERT_FILE", "SSL_CERT_DIR",
              "NODE_EXTRA_CA_CERTS")
_INHERITED_PRIVATE = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
                      "http_proxy", "https_proxy", "no_proxy", "all_proxy")
_ARGV_SAFE = {*_INHERITED, "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "QORQUT_FOLDER_ROOT", "QORQUT_NATIVE_ROOT",
              "LD_LIBRARY_PATH", "GIT_EXEC_PATH", "GIT_TEMPLATE_DIR"}


class LaunchError(RuntimeError):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def prepare_launch(state_dir, spec: dict) -> dict:
    """Writes launch.json and returns its record, which holds the control token: never log it.

    ``env`` maps a name to its value or to None (removed); ``idle_seconds`` 0 never closes an idle session and
    ``ready_seconds`` 0 waits for the driver's announcement."""

    def require(valid, name):
        if not valid:
            raise ValueError(name)

    state_dir = Path(state_dir)
    try:
        agent_id = spec["agent_id"]
        require(str(uuid.UUID(agent_id)) == agent_id == state_dir.name, "agent_id")
        folder = spec["folder"]
        require(isinstance(folder, str) and os.path.isabs(folder) and os.path.isdir(folder), "folder")
        executable = spec["executable"]
        require(executable and isinstance(executable, str), "executable")
        args, env = list(spec.get("args") or ()), dict(spec.get("env") or {})
        require(all(isinstance(item, str) for item in args), "args")
        require(all(name and isinstance(name, str) and isinstance(value, (str, type(None))) for name, value in env.items()),
                "env")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise LaunchError("invalid_launch", f"bad launch field: {error.args[0] if error.args else 'spec'}") from None
    optional = ("socket_path", "close_seconds", "ready_seconds", "event_limit", "driver", "client", "permission_mode",
                "model", "effort")
    record = {
        **{name: spec[name] for name in optional if spec.get(name) is not None},
        "schema_version": layout.SCHEMA_VERSION, "agent_id": agent_id, "folder": folder, "executable": executable,
        "args": args, "env": env, "resume_session_id": spec.get("resume_session_id"),
        "idle_seconds": spec.get("idle_seconds", 900), "token": spec.get("token") or secrets.token_urlsafe(32),
        "instance": spec.get("instance") or str(uuid.uuid4()),
    }
    layout.write_json_private(state_dir / layout.LAUNCH_FILE, record)
    return record


def host_environment(extra: dict | None = None) -> dict:
    import qorqut
    from qorqut import native_paths
    env = {name: os.environ[name] for name in (*_INHERITED, *_INHERITED_PRIVATE) if name in os.environ}
    env.setdefault("PATH", os.defpath)
    env.setdefault("LANG", "C.UTF-8")
    env = native_paths.environment(env)
    own = str(Path(qorqut.__file__).resolve().parents[1])
    others = [os.path.abspath(item) for item in os.environ.get("PYTHONPATH", "").split(os.pathsep) if item]
    env.update(PYTHONPATH=os.pathsep.join(dict.fromkeys([own, *others])), PYTHONDONTWRITEBYTECODE="1")
    return {**env, **(extra or {})}


def host_argv(state_dir, python=None) -> list:
    # -P keeps the working directory off sys.path; another interpreter may be too old for it.
    isolated = python in (None, sys.executable) and sys.version_info >= (3, 11)
    return [python or sys.executable, "-B", *(["-P"] if isolated else []), "-m", layout.HOST_MODULE, "--state", str(state_dir)]


class DetachedLauncher:
    def __init__(self, extra_environment: dict | None = None):
        self.extra_environment = {**(extra_environment or {})}
        self.exit_codes: dict = {}      # str(state directory) -> exit status

    def active(self, state_dir) -> bool:
        return layout.lock_held(Path(state_dir, layout.LOCK_FILE))

    def start(self, state_dir) -> bool:
        if self.active(state_dir):
            return False
        with private_files.open_private_file(Path(state_dir), layout.LOG_FILE, append=True) as log:
            child = processes.start_in_background(
                host_argv(Path(state_dir)), env=host_environment(self.extra_environment), cwd=NEUTRAL_DIRECTORY,
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True)

        def reap():
            self.exit_codes[str(Path(state_dir))] = child.wait()

        threading.Thread(target=reap, name="managed-host-reaper", daemon=True).start()
        return True

    def stop(self, state_dir):
        """Nothing: a detached host is closed through its control socket only."""


def unit_name(state_dir) -> str:
    path = Path(state_dir)
    return f"qorqut-managed-{hashlib.sha256(str(path.parent).encode()).hexdigest()[:12]}-{path.name}.service"


def _outside_private_mounts(path):
    return places.outside_private_mounts(path)


def _require_linux():
    if platform.family() != "linux":
        raise LaunchError("systemd_unavailable", "systemd services are supported only on Linux")


@contextlib.contextmanager
def _reported_failures():
    try:
        yield
    except (OSError, subprocess.SubprocessError) as error:
        raise LaunchError("systemd_unavailable",
                          f"{places.SYSTEMCTL_NAME} could not be run: {type(error).__name__}") from error


class UserUnitLauncher:
    """For Linux service installs: a transient user unit outlives a restart of the service, whose own children do not."""

    _RUNNING = ("active", "activating", "reloading")

    def __init__(self, runner=subprocess.run, sleep=time.sleep, outside=_outside_private_mounts, extra_environment=None):
        self.runner = runner
        self.sleep = sleep
        self.outside = outside
        self.extra_environment = {**(extra_environment or {})}

    def state(self, unit) -> str:
        if UNIT.fullmatch(unit) is None:
            raise LaunchError("invalid_launch", "the host unit name is invalid")
        _require_linux()
        try:
            with _reported_failures():
                return places.session_host_state(unit, runner=self.runner)
        except UnsupportedSystem:
            raise LaunchError("systemd_unavailable", "the application user's systemd manager is not reachable (enable "
                              "lingering for that user and check its user manager)") from None

    def active(self, state_dir) -> bool:
        return self.state(unit_name(state_dir)) in self._RUNNING

    def start(self, state_dir) -> bool:
        unit = unit_name(state_dir)
        for _ in range(50):
            found = self.state(unit)
            if found != "deactivating":
                break
            self.sleep(0.2)
        if found in self._RUNNING:
            return False
        directory = Path(self.outside(state_dir))
        env = host_environment(self.extra_environment)
        private = {name: value for name, value in env.items() if name not in _ARGV_SAFE}
        if private:
            _add_host_environment(Path(state_dir), private)
        command = [str(self.outside(sys.executable)), *host_argv(directory)[1:]]
        with _reported_failures():
            done = places.run_session_host(
                unit=unit, description="Qorqut managed agent host", working_directory=NEUTRAL_DIRECTORY, stop_timeout=40,
                command=command, log_directory=directory, log_name=layout.LOG_FILE, runner=self.runner,
                environment={name: value for name, value in env.items() if name in _ARGV_SAFE})
        if not done.returncode:
            return True
        if self.active(state_dir):      # another start of the same unit won
            return False
        said = done.stderr.strip().splitlines() or ["no detail"]
        raise LaunchError("systemd_unavailable", f"{places.SYSTEMD_RUN_NAME} could not start the host: {said[0][:200]}")

    def stop(self, state_dir):
        """Only for a verified host that ignored its close request."""
        _require_linux()
        with _reported_failures():
            places.stop_session_host(unit_name(state_dir), runner=self.runner)


def _add_host_environment(state_dir: Path, private: dict) -> None:
    path = state_dir / layout.LAUNCH_FILE
    record = layout.read_json(path, layout.LAUNCH_LIMIT)
    if record is None:
        raise LaunchError("invalid_launch", "launch.json is missing or not private")
    layout.write_json_private(path, {**record, "host_env": {**private}})


def behind_private_mount(path) -> bool:
    try:
        return Path(_outside_private_mounts(path)) != Path(path)
    except Exception:
        return False


def default_launcher(extra_environment=None, state_dir=None):
    """A unit runs outside a private bind mount of the service, where the agent's folder is another one or missing: behind
    such a mount the host is started detached."""
    from qorqut import native_paths
    detached = (native_paths.root() is not None or native_paths.folder_root() is not None or platform.family() == "mac"
                or state_dir is not None and behind_private_mount(state_dir))
    return DetachedLauncher(extra_environment) if detached else UserUnitLauncher(extra_environment=extra_environment)


@dataclass
class VerifiedHost:
    state_dir: Path
    agent_id: str
    instance: str
    host_pid: int
    host_identity: str
    claude_pid: int | None
    claude_identity: str | None
    session_id: str | None
    transcript_path: str | None
    state: str
    hello: dict = field(repr=False, default_factory=dict)
    agent_client: str | None = None     # "claude" or "codex"

    @property
    def owner(self) -> str:
        return layout.host_owner(self.host_pid, self.host_identity)

    def client(self, timeout: float = 5.0) -> HostClient:
        return HostClient(self.state_dir, timeout=timeout, expect_instance=self.instance)


@dataclass
class Inspection:
    """``status``: running, starting, absent (lock free) or unverified (lock held, not provably ours: leave it alone)."""

    status: str
    reason: str = ""
    host: VerifiedHost | None = None


_silent: dict = {}      # a host that let hello time out -> (when, reason), so that polls do not each wait for it
_silent_lock = threading.Lock()


def inspect_host(state_dir, *, timeout: float = 3.0, clock=time.monotonic) -> Inspection:
    state_dir = Path(state_dir)
    if not layout.lock_held(state_dir / layout.LOCK_FILE):
        return Inspection("absent", "lock_free")
    record = layout.read_host(state_dir)
    starting = record is not None and record["state"] == "starting"
    if record is None or starting and not (state_dir / layout.TOKEN_FILE).exists():
        return Inspection("starting", "no_record")
    if not layout.recorded_alive(record, "host"):
        return Inspection("unverified", "host_identity")
    pid, identity, instance = (record.get(name) for name in ("host_pid", "host_identity", "instance"))
    if not layout.host_command_matches(pid, state_dir):
        return Inspection("unverified", "host_command")
    if starting:
        return Inspection("starting", "starting")
    key = str(state_dir), pid, identity, instance
    with _silent_lock:
        when, reason = _silent.get(key, (None, ""))
        if when is not None and clock() - when < NEGATIVE_CACHE_SECONDS:
            return Inspection("unverified", reason)
        _silent.pop(key, None)
    try:
        hello = HostClient(state_dir, timeout=timeout, expect_instance=instance).hello()
    except HostUnavailable as error:
        reason = "hello_" + error.reason
        if error.reason == "timeout":
            with _silent_lock:
                if len(_silent) > 256:
                    _silent.clear()
                _silent[key] = clock(), reason
        return Inspection("unverified", reason)
    expected = {"status": "ok", "agent_id": state_dir.name, "instance": instance, "host_pid": pid, "host_identity": identity}
    if record.get("agent_id") != state_dir.name or any(hello.get(name) != value for name, value in expected.items()):
        return Inspection("unverified", "hello_mismatch")
    claude_pid, claude_identity = hello.get("claude_pid"), hello.get("claude_identity")
    if claude_pid is None:
        if hello.get("state") == "ready":
            return Inspection("unverified", "claude_missing")
    elif not layout.descends_from(claude_pid, pid):
        return Inspection("unverified", "claude_not_descendant")
    elif claude_identity is not None and not layout.process_alive(claude_pid, claude_identity):
        return Inspection("unverified", "claude_identity")
    client = hello.get("client")
    return Inspection("running", host=VerifiedHost(
        state_dir, state_dir.name, instance, pid, identity, claude_pid, claude_identity, hello.get("session_id"),
        hello.get("transcript_path"), hello.get("state") or record["state"], hello,
        client if isinstance(client, str) else None))


def verify_host(state_dir, **options) -> VerifiedHost | None:
    return inspect_host(state_dir, **options).host


def running_hosts(root, *, clean: bool = False) -> dict:
    found = {}
    for directory in sorted(Path(root).iterdir()) if Path(root).is_dir() else ():
        if directory.is_symlink() or not directory.is_dir():
            continue
        inspection = inspect_host(directory)
        if inspection.host:
            found[directory.name] = inspection.host
        elif clean and inspection.status == "absent":
            layout.clean_stale(directory)
    return found


def wait_until_gone(state_dir, timeout: float = 30.0, sleep=time.sleep) -> bool:
    deadline = time.monotonic() + timeout
    while held := layout.lock_held(Path(state_dir, layout.LOCK_FILE)):
        if time.monotonic() >= deadline:
            break
        sleep(0.05)
    return not held


def start_host(state_dir, spec: dict, *, launcher=None, timeout: float = START_TIMEOUT, grace: float = 2.0,
               sleep=time.sleep) -> VerifiedHost:
    """The verified host that already runs, or a new one once it is ready. The caller holds the agent's lifecycle lock.

    A host that is still starting at ``timeout`` is left alone: the next call waits for the same start. ``grace`` is how long
    a launched host may take to show that it runs at all (to take its lock)."""
    try:
        state_dir = layout.private_directory(state_dir)
    except (OSError, ValueError):
        raise LaunchError("invalid_launch", "the state directory is not private to this user") from None
    launcher = launcher or default_launcher(state_dir=state_dir)
    deadline = time.monotonic() + timeout
    inspection = inspect_host(state_dir)
    if inspection.host:
        return inspection.host
    if inspection.status == "unverified":
        raise LaunchError("host_unverified", inspection.reason)
    if inspection.status == "starting":
        return _wait_ready(state_dir, None, deadline, sleep, grace)
    layout.clean_stale(state_dir)
    (state_dir / layout.HOST_FILE).unlink(missing_ok=True)
    instance = prepare_launch(state_dir, spec)["instance"]
    try:
        launcher.start(state_dir)
        return _wait_ready(state_dir, instance, deadline, sleep, grace)
    finally:
        (state_dir / layout.LAUNCH_FILE).unlink(missing_ok=True)


def _wait_ready(state_dir, instance, deadline, sleep, grace):
    began = time.monotonic()
    while True:
        record = layout.read_host(state_dir)
        state = record["state"] if record else None
        if record and (instance is None or record.get("instance") in (instance, None)):
            if state == "ready" and (host := verify_host(state_dir)):
                return host
            if state in ("failed", "closed"):
                ending = record.get("exit") or {}
                raise LaunchError(str(ending.get("reason") or "host_failed"), str(ending.get("detail") or ""))
        if (state is None or state in layout.LIVE_STATES) and time.monotonic() - began > grace \
                and not layout.lock_held(state_dir / layout.LOCK_FILE):
            raise LaunchError("host_did_not_start", "the host exited without reporting")
        if time.monotonic() >= deadline:
            raise LaunchError("not_ready", "the session did not become ready in time")
        sleep(0.05)
