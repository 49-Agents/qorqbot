from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from qorqut_system import channel, locks, places, private_files, processes

SCHEMA_VERSION = PROTOCOL = 1
EXIT_STOPPED = 0
EXIT_FAILED = 1
EXIT_BUSY = 75
EXIT_CONFIG = 78
HOST_MODULE = "qorqut.managed_runtime.host"

LOCK_FILE = "host.lock"
HOST_FILE = "host.json"
TOKEN_FILE = "token"
SOCKET_FILE = "control.sock"
EVENTS_FILE = "events.jsonl"
SENT_FILE = "sent.jsonl"
LOG_FILE = "host.log"
LAUNCH_FILE = "launch.json"

LIVE_STATES = ("starting", "ready", "closing")
SHORT_FOLDER_PREFIX = "qorqut-managed-"
HOST_RECORD_LIMIT = 64 * 1024
LAUNCH_LIMIT = 4 * 1024 * 1024
ANCESTOR_HOPS = 24


def state_root(paths) -> Path:
    return Path(paths.runtime, "managed-agents")


def agent_state(paths, agent_id) -> Path:
    return state_root(paths) / str(agent_id)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _only_mine(target, is_kind):
    info = private_files.stat_folder(target)
    return info if is_kind(info.st_mode) and private_files.is_mine(info) and private_files.is_private(info) else None


def private_directory(path) -> Path:
    path = Path(path)
    if path.is_symlink():
        raise ValueError("state path is a symlink")
    private_files.make_folder_path(path, mode=0o700, parents=True)
    if not _only_mine(path, stat.S_ISDIR):
        raise ValueError("state directory is not private to this user")
    return path


def write_private(path, data: bytes) -> None:
    folder, name = Path(path).parent, Path(path).name
    private_files.replace_entry(folder, name, data, prefix=f".{name}.{os.getpid()}.", suffix=".tmp", token_bytes=4,
                                chmod=False)


def write_json_private(path, value) -> None:
    write_private(path, json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def read_private(path, limit: int) -> bytes:
    """OSError or ValueError for anything but a private regular file of at most ``limit`` bytes."""
    descriptor = private_files.open_read(Path(path).parent, Path(path).name)
    try:
        info = _only_mine(descriptor, stat.S_ISREG)
        if not info:
            raise ValueError("not a private file")
        if info.st_size <= limit:
            with open(descriptor, "rb", closefd=False) as stream:
                data = stream.read(limit + 1)
            if len(data) <= limit:
                return data
        raise ValueError("file too large")
    finally:
        os.close(descriptor)


def read_json(path, limit: int = HOST_RECORD_LIMIT):
    try:
        found = json.loads(read_private(path, limit))
    except (OSError, ValueError, TypeError):
        found = None
    return found if isinstance(found, dict) else None


def read_host(state) -> dict | None:
    record = read_json(Path(state, HOST_FILE)) or {}
    known = record.get("schema_version") == SCHEMA_VERSION and record.get("state") in (*LIVE_STATES, "closed", "failed")
    return record if known else None


def read_token(state) -> str | None:
    try:
        return read_private(Path(state, TOKEN_FILE), 256).decode("ascii").strip() or None
    except (OSError, ValueError):
        return None


def read_events_file(state, since: int = 0, limit: int = 1000) -> list:
    try:
        lines = read_private(Path(state, EVENTS_FILE), 64 * 1024 * 1024).decode(errors="replace").splitlines()
    except (OSError, ValueError):
        return []
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:      # the last line may be torn
            continue
        if isinstance(event, dict) and isinstance(event.get("seq"), int) and event["seq"] > since:
            events.append(event)
            if len(events) >= limit:
                break
    return events


def _lockable(descriptor):
    return SimpleNamespace(fileno=lambda: descriptor)


def lock_held(path) -> bool:
    try:
        descriptor = locks.open_descriptor(Path(path).parent, Path(path).name)
    except OSError as error:        # a lock that cannot be read counts as held
        return not isinstance(error, FileNotFoundError)
    try:
        locks.acquire(_lockable(descriptor), exclusive=False, wait=False)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


def acquire_lock(descriptor, attempts: int = 20, delay: float = 0.05) -> bool:
    """Retries because ``lock_held`` probes hold a shared lock for an instant."""
    for left in reversed(range(max(1, attempts))):
        try:
            locks.acquire(_lockable(descriptor), wait=False)
            return True
        except BlockingIOError:
            if left:
                time.sleep(delay)
    return False


def process_identity(pid):
    return processes.identity(pid)


def process_alive(pid, identity) -> bool:
    try:
        return process_identity(pid) == identity and not processes.is_zombie(pid)
    except (OSError, ValueError, IndexError, TypeError):
        return False


def recorded_alive(record, who) -> bool:
    """Whether the exact process that a host record names still runs; ``who`` is "host" or "claude"."""
    pid, identity = record.get(who + "_pid"), record.get(who + "_identity")
    return isinstance(pid, int) and not isinstance(pid, bool) and bool(identity) and process_alive(pid, identity)


def terminate_process(pid, identity, term_wait: float = 3.0, kill_wait: float = 2.0) -> bool:
    """True only when exactly this process was running and is gone."""
    return processes.stop_identified_process(pid, identity, term_wait=term_wait, kill_wait=kill_wait)


def process_ticks(identity) -> str:
    return str(identity).rpartition(":")[2]


def host_owner(pid, identity) -> str:
    return f"host:{int(pid)}:{process_ticks(identity)}"


def parent_of(pid):
    return processes.parent_pid(pid)


def descends_from(pid, ancestor, hops: int = ANCESTOR_HOPS) -> bool:
    try:
        pid, ancestor = int(pid), int(ancestor)
        while pid != ancestor and pid > 1 and hops > 0:
            pid, hops = parent_of(pid), hops - 1
    except (OSError, ValueError, TypeError, IndexError):
        return False
    return pid == ancestor


def host_command(pid):
    try:
        return processes.cmdline(pid)
    except (OSError, ValueError, TypeError, ImportError):
        return None


def host_command_matches(pid, state) -> bool:
    argv = list(host_command(pid) or ())
    if HOST_MODULE not in argv or "--state" not in argv[:-1]:
        return False
    given = argv[argv.index("--state") + 1]
    try:
        return given == str(state) or os.path.samefile(given, state)
    except OSError:
        return False


def socket_fits(path) -> bool:
    return channel.path_fits(path)


def socket_path_for(state, unique=None):
    """``(path, fallback)``; ``unique`` keeps installations that see their state at the same path out of one short folder."""
    if socket_fits(Path(state, SOCKET_FILE)):
        return Path(state, SOCKET_FILE), False
    seed = f"{Path(state)}\0{unique}" if unique else str(Path(state))
    name = SHORT_FOLDER_PREFIX + hashlib.sha256(os.fsencode(seed)).hexdigest()[:12]
    for base in filter(None, (places.run_folder(), places.temporary_folder(), Path("/tmp"))):
        path = base / name / SOCKET_FILE
        if not socket_fits(path):
            continue
        try:
            private_files.make_folder_path(path.parent, mode=0o700)
        except FileExistsError:
            pass
        except OSError:
            continue
        if _only_mine(path.parent, stat.S_ISDIR):
            return path, True
    raise RuntimeError("socket_directory_unsafe")


def socket_identity(path):
    """``(device, inode)`` of a socket file, by which a host knows its own; None when there is none."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISSOCK(info.st_mode) else None


def peer_credentials(connection):
    """``(pid, uid)``, each None where the platform cannot say."""
    return channel.peer(connection)


def clean_stale(state) -> bool:
    """Call with the lock seen free. True when the client of a killed host still ran and was stopped."""
    state = Path(state)
    raw = read_json(state / HOST_FILE) or {}
    # A free lock with a live host: another installation's host, seen through a copy mounted at the same path.
    if recorded_alive(raw, "host") and host_command_matches(raw["host_pid"], state):
        return False
    stopped = not lock_held(state / LOCK_FILE) and terminate_process(raw.get("claude_pid"), raw.get("claude_identity"))
    record = read_host(state) or {}
    for name in (TOKEN_FILE, LAUNCH_FILE):
        (state / name).unlink(missing_ok=True)
    sockets = [state / SOCKET_FILE]
    if record.get("socket_fallback") and isinstance(record.get("socket_path"), str):
        sockets.append(Path(record["socket_path"]))
    for path in sockets:
        try:
            if socket_identity(path):
                path.unlink()
        except OSError:
            pass
    folder = sockets[-1].parent
    try:
        if len(sockets) > 1 and folder.name.startswith(SHORT_FOLDER_PREFIX):
            folder.rmdir()
    except OSError:
        pass
    if record.get("state") in LIVE_STATES:
        ending = {"code": None, "reason": "host_gone"}
        if stopped:
            ending["claude_terminated"] = True
        try:
            write_json_private(state / HOST_FILE, {**record, "state": "failed", "exit": ending})
        except OSError:
            pass
    return stopped
