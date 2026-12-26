from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from .errors import UnsupportedSystem
from .host_unix import _unescape

SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"
SYSTEMCTL_NAME = "systemctl"
SYSTEMD_RUN_NAME = "systemd-run"


def data_folder() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")


def run_folder() -> Path | None:
    folder = Path("/run/user/%d" % os.getuid())
    with suppress(OSError):
        if folder.is_dir() and not folder.is_symlink() and folder.stat().st_uid == os.geteuid():
            return folder
    return None


def temporary_folder() -> Path:
    return Path(tempfile.gettempdir())


def channel_path_limit() -> int:
    """In bytes, the final NUL included."""
    return 104 if sys.platform == "darwin" else 108


def channel_path_fits(path) -> bool:
    return len(os.fsencode(str(path))) < channel_path_limit()


def service_manager_available() -> bool:
    return sys.platform.startswith("linux") and Path(SYSTEMD_RUN).is_file()


def require_service_manager() -> None:
    if not service_manager_available():
        raise UnsupportedSystem("A session host needs the systemd user manager, which is available on Linux only")


def service_manager_environment() -> dict:
    runtime = "/run/user/%d" % os.getuid()
    bus = runtime + "/bus"
    return {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "XDG_RUNTIME_DIR": runtime,
            **({"DBUS_SESSION_BUS_ADDRESS": "unix:path=" + bus} if Path(bus).exists() else {})}


def session_host_command(*, unit, description, working_directory, stop_timeout, command, log_directory=None,
                         log_name=None, environment=()) -> list:
    logs = [] if log_directory is None else [
        f"--property={stream}=append:{log_directory}/{log_name}" for stream in ("StandardOutput", "StandardError")]
    return [SYSTEMD_RUN, "--user", "--unit=" + unit, "--collect", "--quiet", "--description=" + description,
            f"--working-directory={working_directory}", "--property=TimeoutStopSec=%d" % int(stop_timeout), *logs,
            *(f"--setenv={name}={value}" for name, value in dict(environment).items()), "--", *map(str, command)]


def _run(runner, argv, timeout):
    return runner(argv, env=service_manager_environment(), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                  timeout=timeout, check=False)


def run_session_host(*, unit, description, working_directory, stop_timeout, command, log_directory=None, log_name=None,
                     environment=(), runner=subprocess.run, timeout=30) -> subprocess.CompletedProcess:
    return _run(runner, session_host_command(
        unit=unit, description=description, working_directory=working_directory, stop_timeout=stop_timeout,
        command=command, log_directory=log_directory, log_name=log_name, environment=environment), timeout)


def session_host_state(unit, *, runner=subprocess.run) -> str:
    shown = _run(runner, [SYSTEMCTL, "--user", "show", unit, "--property=LoadState,ActiveState"], 10)
    if shown.returncode != 0:
        raise UnsupportedSystem("The application user's systemd manager is not reachable")
    state = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
    return state.get("ActiveState", "inactive") if state.get("LoadState") == "loaded" else "inactive"


def stop_session_host(unit, *, runner=subprocess.run) -> subprocess.CompletedProcess:
    return _run(runner, [SYSTEMCTL, "--user", "stop", unit], 60)


def service_main_pid(service) -> int:
    """Asks the system's service manager, not the user's."""
    return int(subprocess.check_output([SYSTEMCTL_NAME, "show", service, "-p", "MainPID", "--value"]))


def _below(path, parent):
    if path == parent:
        return ""
    prefix = parent if parent.endswith("/") else parent + "/"
    return path[len(prefix):] if path.startswith(prefix) else None


def outside_private_mounts(path, table=None, same=os.path.samefile):
    """The same file by a path that is valid outside this process's private bind mounts, else ``path`` itself.

    ``table`` is the text of a ``mountinfo`` file, this process's own by default."""
    path = Path(path)
    if sys.platform != "linux":
        return path
    try:
        lines = (Path("/proc/self/mountinfo").read_text() if table is None else table).splitlines()
    except OSError:
        return path
    mounts = [(row[2], _unescape(row[3]), _unescape(row[4])) for row in (line.split(" ") for line in lines)
              if len(row) >= 5]
    text = str(path)
    # The deepest mount point holds the path; of equal ones the later mount lies on top.
    holder = max((mount for mount in reversed(mounts) if _below(text, mount[2]) is not None),
                 key=lambda mount: len(mount[2]), default=None)
    if holder is None or holder[1] == "/":
        return path
    device, root, point = holder
    rest = _below(text, point)
    inside = root.rstrip("/") + "/" + rest if rest else root
    for mount in sorted(mounts, key=lambda mount: len(mount[1])):
        rest = _below(inside, mount[1])
        if mount[0] != device or rest is None or mount[1:] == holder[1:]:
            continue
        candidate = Path(mount[2]) / rest
        with suppress(OSError):
            if str(candidate) != text and same(candidate, path):
                return candidate
    return path
