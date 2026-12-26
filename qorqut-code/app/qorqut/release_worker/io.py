from __future__ import annotations

from contextlib import contextmanager
import hashlib
from itertools import takewhile
import json
import os
from pathlib import Path
import re
import shutil
import socket
from textwrap import indent
import threading
import time
from typing import Any, Iterator
import uuid

from qorqut_system import private_files, processes

from .errors import ReleaseError, UncertainRemoteEffect, refuse

_REDACTED = "<redacted>"
_SECRET_KEY = re.compile(r"token|secret|password|passwd|credential|private[_-]?key|api[_-]?key|bearer|cookie", re.I)
# Applied in this order; group 1 is what stays readable.
_SECRET_TEXT = [re.compile(pattern, re.I) for pattern in (
    r"(\b(?:bearer|token|password|passwd|secret|api[_-]?key)\s*[=:]\s*)[^\s,;]+",
    r"(\b(?:bearer|basic)\s+)[^\s,;]+",
    r"(\bcookie:\s*)[^\r\n]+",
)]
_AUTH_HEADER = re.compile(r"(\b(?:authorization|proxy-authorization):)([^\r\n]*)", re.I)
_AUTH_SCHEME = re.compile(r"\s*(?:bearer|basic)\s", re.I)
_SECRET_FLAG = re.compile(
    r"(?:--?|/)(?:token|secret|password|passwd|api[_-]?key|authorization|cookie|credential|private[_-]?key)", re.I)
_HEADER_NAME = re.compile(r"(?:authorization|proxy-authorization|cookie):?", re.I)


def _redact_items(items):
    following = None  # what the previous item announced: a secret "value", or a "header" whose scheme may come first
    for item in items:
        text = item.strip() if isinstance(item, str) else ""
        if following == "header" and text.lower() in {"bearer", "basic"}:
            following = "value"
            yield item
        elif following:
            following = None
            yield _REDACTED
        else:
            following = "value" if _SECRET_FLAG.fullmatch(text) else "header" if _HEADER_NAME.fullmatch(text) else None
            yield item if following else redact(item)


def redact(value: Any, *, key: str | None = None) -> Any:
    if key and _SECRET_KEY.search(key):
        return _REDACTED
    if isinstance(value, dict):
        return {str(name): redact(item, key=str(name)) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return list(_redact_items(value))
    if isinstance(value, str):
        for pattern in _SECRET_TEXT:
            value = pattern.sub(rf"\1{_REDACTED}", value)
        return _AUTH_HEADER.sub(lambda found: found[0] if _AUTH_SCHEME.match(found[2]) else f"{found[1]} {_REDACTED}", value)
    return value


def canonical(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()


def digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


def text_digest(text):
    """Bare hex, without the sha256: prefix of the other digests."""
    return hashlib.sha256(text.encode()).hexdigest()


def file_digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1 << 20):
            hasher.update(block)
    return "sha256:" + hasher.hexdigest()


def _plain_path(value):
    path = Path(value) if isinstance(value, (str, os.PathLike)) else Path()
    refuse(not path.is_absolute() or ".." in path.parts, "Release paths must be absolute and normalized")
    refuse(path.parent == path, "Release paths may not be the filesystem root")
    refuse(any(part.is_symlink() for part in (path, *path.parents)), "Release paths may not cross symbolic links")
    return path


def checked_path(value: Any, root: Path | None = None) -> Path:
    path = _plain_path(value)
    if root is not None:
        refuse(not path.is_relative_to(_plain_path(root)),
               "Every release input/output must be inside the selected independent workspace")
    return path


def normalized_path(value, field, root=None):
    path = checked_path(value, root) if value and isinstance(value, str) else None
    refuse(str(path) != value, f"{field} must be a normalized absolute path")
    return path


def fsync_directory(path):
    private_files.fsync_directory(path)


def durable_makedirs(path: Path, *, anchor: Path | None = None, mode: int = 0o700) -> None:
    """anchor must exist, so that a missing mountpoint is never created."""
    path = Path(os.path.abspath(path))
    chain = [path, *path.parents]
    if anchor is not None:
        anchor = Path(os.path.abspath(anchor))
        refuse(anchor not in chain or not anchor.is_dir(), "directory must belong to an existing owned anchor")
        pending = chain[:chain.index(anchor)]
    else:
        pending = list(takewhile(lambda directory: not directory.exists(), chain))
        ancestor = chain[len(pending)]
        refuse(ancestor.is_symlink() or not ancestor.is_dir(), "directory creation has a nonregular ancestor")
        fsync_directory(ancestor.parent)
    for directory in reversed(pending):
        try:
            directory.mkdir(mode=mode)
        except FileExistsError:
            refuse(directory.is_symlink() or not directory.is_dir(), "owned directory path is nonregular")
        fsync_directory(directory.parent)
    fsync_directory(path)


def atomic_write(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    folder = path.parent
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = folder / f".{path.name}.{os.getpid()}.tmp"
    descriptor = private_files.open_entry(folder, temporary.name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode=mode)
    try:
        with open(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(descriptor)
        os.replace(temporary, path)
        private_files.set_private(path, mode=mode)
        fsync_directory(folder)
    finally:
        temporary.unlink(missing_ok=True)


def atomic_json(path: Path, value: Any, *, mode: int = 0o600, redact_values: bool=True) -> None:
    atomic_write(path, canonical(redact(value) if redact_values else value), mode=mode)


_LOCK_LEASE_SECONDS = 120.0
_LOCK_HEARTBEAT_SECONDS = 20.0
_LOCK_ACTIVE_GRACE_SECONDS = 600.0

# Python programs that keep the lock's owner record on a remote destination. Hosts run versions of them side by side: every
# byte that is sent is fixed.
_PATHS = '''owner_path = os.path.join(directory, "owner.json")
owner_lock_path = os.path.join(directory, "owner.lock")
'''
_READ = '''try:
    with open(owner_lock_path, "a+") as owner_lock:
        fcntl.flock(owner_lock.fileno(), fcntl.LOCK_EX)
        with open(owner_path, encoding="utf-8") as stream:
            owner = json.load(stream)
'''
_WRITE = indent('''temporary = owner_path + ".tmp-" + uuid.uuid4().hex
with open(temporary, "w", encoding="utf-8") as stream:
    json.dump(owner, stream, sort_keys=True, separators=(",", ":"))
    stream.flush()
    os.fsync(stream.fileno())
os.replace(temporary, owner_path)
''', " " * 8)
_IMPORTS = '''
import fcntl, json, os, sys, time, uuid
'''
_COMMAND = f'''{_IMPORTS}directory, token, command = sys.argv[1], sys.argv[2], sys.argv[3]
{_PATHS}{_READ}'''
_MISMATCH = '''        if owner.get("owner") != token:
            print("owner-mismatch")
            raise SystemExit(2)
'''
_LOST = '''except (OSError, ValueError):
    print("lost")
    raise SystemExit(2)
'''

_LOCK_ACQUIRE = '''
import fcntl, json, os, shutil, signal, socket, sys, time, uuid

directory, token, lease = sys.argv[1], sys.argv[2], float(sys.argv[3])
''' + _PATHS + '''parent = os.path.dirname(directory)
os.makedirs(parent, mode=0o700, exist_ok=True)

def process_start(pid):
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None

def process_live(owner):
    if owner.get("host") != socket.gethostname():
        return True
    try:
        pid = int(owner["pid"])
    except (KeyError, TypeError, ValueError):
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OverflowError:
        return True
    except PermissionError:
        return True
    recorded = owner.get("process_start")
    current = process_start(pid)
    return not recorded or not current or recorded == current

def read_owner():
    with open(owner_lock_path, "a+") as owner_lock:
        fcntl.flock(owner_lock.fileno(), fcntl.LOCK_SH)
        with open(owner_path, encoding="utf-8") as stream:
            value = json.load(stream)
    if not isinstance(value, dict) or not value.get("owner"):
        raise ValueError("invalid owner record")
    return value

def write_owner(value):
    temporary = owner_path + ".tmp-" + uuid.uuid4().hex
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, owner_path)

def cancel_pending(expected_owner=None):
''' + indent(_READ, "    ") + '''            if expected_owner is not None and owner.get("owner") != expected_owner:
                return "owner-mismatch"
            now = time.time()
            if float(owner.get("heartbeat_at", 0)) + float(owner.get("lease_seconds", 0)) > now:
                return "lease-active"
            active = owner.get("active_command")
            if not isinstance(active, dict) or active.get("state") != "pending_launch":
                return "already-launched"
            if active.get("pid"):
                return "already-launched"
            active["state"] = "cancelled"
            active["cancelled_at"] = now
            owner["heartbeat_at"] = now
            write_owner(owner)
        return "cancelled"
    except (OSError, ValueError, TypeError):
        return "invalid"

def active_process_live(active):
    if not isinstance(active, dict):
        return False
    return process_live(active)

def remove_stale():
    stale = directory + ".stale-" + uuid.uuid4().hex
    try:
        os.rename(directory, stale)
    except FileNotFoundError:
        return
    shutil.rmtree(stale, ignore_errors=True)

for attempt in range(20):
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        try:
            owner = read_owner()
        except (OSError, ValueError):
            print("busy-corrupt")
            raise SystemExit(3)
        active = owner.get("active_command")
        if isinstance(active, dict) and active.get("state") == "pending_launch":
            outcome = cancel_pending()
            if outcome == "cancelled":
                remove_stale()
                continue
            if outcome == "lease-active":
                print("busy")
                raise SystemExit(2)
            try:
                owner = read_owner()
            except (OSError, ValueError):
                print("busy-corrupt")
                raise SystemExit(3)
            active = owner.get("active_command")
        active_dead = False
        if isinstance(active, dict):
            if active_process_live(active):
                print("busy-active")
                raise SystemExit(2)
            # The command identity was checked against the destination
            # process table above.  Once that process is confirmed dead, the
            # active marker is safe to reconcile even if the guardian that
            # originally owned the lease is still around.
            active_dead = True
        if float(owner.get("heartbeat_at", 0)) + float(owner.get("lease_seconds", 0)) > time.time():
            print("busy")
            raise SystemExit(2)
        if active_dead:
            remove_stale()
            continue
        if process_live(owner):
            # A live holder gets time to observe its expired lease and exit;
            # takeover is never forced while its process is still present.
            time.sleep(1)
            continue
        remove_stale()
        continue

    read_fd, write_fd = os.pipe()
    child = os.fork()
    if child:
        os.close(write_fd)
        message = os.read(read_fd, 256).decode()
        os.close(read_fd)
        sys.stdout.write(message)
        sys.stdout.flush()
        os._exit(0 if message.startswith("acquired:") else 1)

    os.close(read_fd)
    try:
        os.setsid()
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        owner = {
            "protocol": 1,
            "owner": token,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "process_start": process_start(os.getpid()),
            "started_at": time.time(),
            "heartbeat_at": time.time(),
            "lease_seconds": lease,
        }
''' + _WRITE + '''        os.write(write_fd, f"acquired:{os.getpid()}".encode())
        os.close(write_fd)
        for fd in (0, 1, 2):
            try:
                os.close(fd)
            except OSError:
                pass
        while True:
            time.sleep(2)
            try:
                current = read_owner()
            except (OSError, ValueError):
                break
            if current.get("owner") != token:
                break
            if float(current.get("heartbeat_at", 0)) + float(current.get("lease_seconds", 0)) <= time.time():
                active = current.get("active_command")
                if isinstance(active, dict) and active.get("state") == "pending_launch":
                    if cancel_pending(token) == "cancelled":
                        remove_stale()
                        break
                    try:
                        current = read_owner()
                    except (OSError, ValueError):
                        break
                    active = current.get("active_command")
                if isinstance(active, dict) and active_process_live(active):
                    continue
                remove_stale()
                break
    except Exception:
        try:
            os.write(write_fd, b"failed")
        except OSError:
            pass
        os._exit(1)
    os._exit(0)

print("acquire-failed")
raise SystemExit(3)
'''

_LOCK_REFRESH = f'''{_IMPORTS}directory, token, lease = sys.argv[1], sys.argv[2], float(sys.argv[3])
{_PATHS}{_READ}{_MISMATCH}''' + '''        now = time.time()
        owner["heartbeat_at"] = now
        active = owner.get("active_command")
        if isinstance(active, dict):
            active["expires_at"] = now + 600.0
''' + _WRITE + '''    print("refreshed")
except (OSError, ValueError):
    print("refresh-failed")
    raise SystemExit(1)
'''

_LOCK_ASSERT = '''
import json, os, sys, time
directory, token = sys.argv[1], sys.argv[2]
try:
    with open(os.path.join(directory, "owner.json"), encoding="utf-8") as stream:
        owner = json.load(stream)
''' + _LOST + '''if owner.get("owner") != token:
    print("lost")
    raise SystemExit(2)
if float(owner.get("heartbeat_at", 0)) + float(owner.get("lease_seconds", 0)) <= time.time():
    print("expired")
    raise SystemExit(3)
print("owned")
'''

_LOCK_MARK = _COMMAND + '''        now = time.time()
        if owner.get("owner") != token or float(owner.get("heartbeat_at", 0)) + float(owner.get("lease_seconds", 0)) <= now:
            print("lost")
            raise SystemExit(2)
        owner["heartbeat_at"] = now
        owner["active_command"] = {
            "id": command,
            "state": "pending_launch",
            "started_at": now,
            "expires_at": now + 600.0,
        }
''' + _WRITE + '''    print("marked")
''' + _LOST

_LOCK_CANCEL = _COMMAND + _MISMATCH + '''        active = owner.get("active_command")
        if not isinstance(active, dict) or active.get("id") != command:
            print("missing")
            raise SystemExit(0)
        if active.get("state") != "pending_launch":
            print("already-launched")
            raise SystemExit(0)
        now = time.time()
        active["state"] = "cancelled"
        active["cancelled_at"] = now
        owner["heartbeat_at"] = now
''' + _WRITE + '''    print("cancelled")
except (OSError, ValueError):
    print("cancel-failed")
    raise SystemExit(1)
'''

_LOCK_CLEAR = _COMMAND + '''        if owner.get("owner") != token:
            print("lost")
            raise SystemExit(2)
        active = owner.get("active_command")
        if isinstance(active, dict) and active.get("id") == command:
            owner.pop("active_command", None)
            owner["heartbeat_at"] = time.time()
''' + indent(_WRITE, "    ") + '''    print("cleared")
''' + _LOST

_LOCK_RELEASE = '''
import fcntl, json, os, shutil, signal, sys, uuid
directory, token = sys.argv[1], sys.argv[2]
''' + _PATHS + '''if not os.path.isdir(directory):
    print("missing")
    raise SystemExit(0)
''' + _READ + _MISMATCH + '''        try:
            os.kill(int(owner.get("pid", 0)), signal.SIGTERM)
        except (ProcessLookupError, ValueError):
            pass
        releasing = directory + ".releasing-" + uuid.uuid4().hex
        try:
            os.rename(directory, releasing)
        except FileNotFoundError:
            print("missing")
            raise SystemExit(0)
        shutil.rmtree(releasing, ignore_errors=True)
except (OSError, ValueError):
    print("owner-invalid")
    raise SystemExit(2)
print("released")
'''


def _process_start(pid):
    try:
        return processes.start_token(pid)
    except (OSError, IndexError):
        return None


def _process_ended(owner, host):
    """True only on proof: a foreign or unreadable identity counts as running."""
    if owner.get("host") != host:
        return False
    try:
        pid = int(owner["pid"])
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (KeyError, TypeError, ValueError, OverflowError, PermissionError):
        return False
    recorded, current = owner.get("process_start"), _process_start(pid)
    return bool(recorded and current and recorded != current)


def _lease_end(owner):
    return float(owner.get("heartbeat_at", 0)) + float(owner.get("lease_seconds", 0))


class InstallationLock:
    """A lock directory with an owner record that a heartbeat thread renews.

    When the executor has a host, the directory is there and a guardian process on that host owns it."""

    def __init__(self, root: Path | dict[str, Any], installation: str, *, executor: Any=None):
        name = re.sub(r"[^a-zA-Z0-9_.-]", "_", installation) + ".lock"
        self.installation = installation
        self.executor = executor
        self.remote_path = None
        if isinstance(root, dict):
            release_root = root.get("release_root")
            folder = Path(str(release_root), ".release-worker") if release_root else Path("/tmp/qorqut-release-locks")
            self.remote_path = str(root.get("lock_path") or folder / name)
        self.path = Path(self.remote_path) if self.remote_path else root / ".locks" / name
        self.lock_directory = Path(f"{self.path}.d")
        self.owner_path = self.lock_directory / "owner.json"
        self.owner_token = uuid.uuid4().hex
        self.host = socket.gethostname()
        self.lease_seconds = _LOCK_LEASE_SECONDS
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread = None
        self._owner_mutex = threading.Lock()
        self._remote_acquired = self._local_acquired = False
        self._lease_lost = False
        self._command_depth = 0
        self._command_id = None
        # Set when a remote command may still run: the lock then outlives this process.
        self._uncertain_command = False

    def _error(self, problem):
        return ReleaseError(f"{problem} for installation {self.installation}")

    def _lost(self):
        self._lease_lost = True
        return self._error("release lock ownership was lost")

    def _remote(self, program, *arguments, check=False):
        argv = ["python3", "-I", "-c", program, f"{self.remote_path}.d", self.owner_token, *arguments]
        return self.executor.run(argv, check=check).strip()

    def _read_owner(self):
        try:
            owner = json.loads(self.owner_path.read_text())
        except (OSError, ValueError) as exc:
            raise ReleaseError(f"lock owner record is missing or invalid for {self.installation}") from exc
        refuse(not isinstance(owner, dict) or not owner.get("owner"), f"lock owner record is invalid for {self.installation}")
        return owner

    @contextmanager
    def _renewed_owner(self):
        """The local owner record, written back afterwards, and the one time that everything stored in it now shares."""
        with self._owner_mutex:
            owner, now = self._read_owner(), time.time()
            if owner["owner"] != self.owner_token:
                raise self._lost()
            yield owner, now
            owner["heartbeat_at"] = now
            atomic_json(self.owner_path, owner, redact_values=False)

    def _discard_directory(self, suffix):
        # Renamed first, so that nobody sees a lock directory that is half removed.
        moved = Path(f"{self.lock_directory}.{suffix}-{uuid.uuid4().hex}")
        try:
            os.rename(self.lock_directory, moved)
        except FileNotFoundError:
            return
        shutil.rmtree(moved, ignore_errors=True)

    def _reclaim_stale(self):
        owner = self._read_owner()
        active = owner.get("active_command")
        refuse(isinstance(active, dict) and float(active.get("expires_at", 0)) > time.time(),
               f"active destination command requires reconciliation for {self.installation}")
        try:
            running = _lease_end(owner) > time.time()
        except (TypeError, ValueError) as exc:
            raise ReleaseError(f"lock owner lease is invalid for {self.installation}") from exc
        if running:
            raise self._error("release already running")
        refuse(not _process_ended(owner, self.host),
               f"stale lock owner is still live or cannot be verified for {self.installation}")
        self._discard_directory("stale")

    def assert_owned(self) -> None:
        if self._lease_lost:
            raise self._lost()
        if self._remote_acquired:
            owned = self._remote(_LOCK_ASSERT) == "owned"
        elif self._local_acquired:
            try:
                owner = self._read_owner()
                owned = owner["owner"] == self.owner_token and _lease_end(owner) > time.time()
            except (ReleaseError, TypeError, ValueError):
                owned = False
        else:
            raise self._error("release lock is not held")
        if not owned:
            raise self._lost()

    def _mark_command(self, command):
        if self._uncertain_command:
            raise self._error("uncertain remote command requires reconciliation")
        self.assert_owned()
        if not self._command_depth:
            command_id = f"{self.owner_token}:{uuid.uuid4().hex}:{command}"
            if self._remote_acquired:
                if self._remote(_LOCK_MARK, command_id) != "marked":
                    raise self._lost()
            else:
                with self._renewed_owner() as (owner, now):
                    if _lease_end(owner) <= now:
                        raise self._lost()
                    owner["active_command"] = {"id": command_id, "started_at": now, "expires_at": now + _LOCK_ACTIVE_GRACE_SECONDS}
            self._command_id = command_id
        self._command_depth += 1

    def _cancel_pending_command(self):
        try:
            return self._remote_acquired and self._remote(_LOCK_CANCEL, self._command_id) == "cancelled"
        except Exception:
            return False

    def _clear_command(self):
        self._command_depth -= 1
        if self._command_depth or self._uncertain_command or self._lease_lost:
            return
        command_id, self._command_id = self._command_id, None
        try:
            self.assert_owned()
            if not self._remote_acquired:
                with self._renewed_owner() as (owner, _):
                    owner.pop("active_command", None)
            elif self._remote(_LOCK_CLEAR, command_id) != "cleared":
                self._lease_lost = True
        except ReleaseError:
            self._lease_lost = True

    @contextmanager
    def _loss_reported(self):
        uncertain = False
        try:
            yield
        except UncertainRemoteEffect:
            uncertain = True
            raise
        finally:
            if self._lease_lost and not uncertain:
                raise self._lost()

    @contextmanager
    def command_scope(self, command: str) -> Iterator[None]:
        self._mark_command(command)
        with self._loss_reported():
            try:
                yield
            except UncertainRemoteEffect:
                # Only a launch that the destination still can cancel is known not to run.
                self._uncertain_command = self._command_depth != 1 or not self._cancel_pending_command()
                raise
            finally:
                self._clear_command()

    @contextmanager
    def hold_scope(self, operation: str) -> Iterator[None]:
        self.assert_owned()
        with self._loss_reported():
            yield

    def guarded(self, executor: Any) -> "LeaseCheckedExecutor":
        return LeaseCheckedExecutor(self, executor)

    def _heartbeat(self):
        interval = min(_LOCK_HEARTBEAT_SECONDS, self.lease_seconds / 3)
        while not self._heartbeat_stop.wait(interval):
            try:
                if self._remote_acquired:
                    self._remote(_LOCK_REFRESH, str(self.lease_seconds))
                else:
                    with self._renewed_owner() as (owner, now):
                        if isinstance(active := owner.get("active_command"), dict):
                            active["expires_at"] = now + _LOCK_ACTIVE_GRACE_SECONDS
            except (OSError, ReleaseError):
                pass  # the next beat retries; assert_owned notices a lease that ran out

    def _acquire_local(self):
        self.lock_directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        for _ in range(3):
            try:
                os.mkdir(self.lock_directory, 0o700)
            except FileExistsError:
                self._reclaim_stale()
                continue
            now, pid = time.time(), os.getpid()
            try:
                atomic_json(self.owner_path, {
                    "protocol": 1, "owner": self.owner_token, "pid": pid, "host": self.host,
                    "process_start": _process_start(pid), "started_at": now, "heartbeat_at": now,
                    "lease_seconds": self.lease_seconds,
                }, redact_values=False)
            except Exception:
                shutil.rmtree(self.lock_directory, ignore_errors=True)
                raise
            self._local_acquired = True
            return
        raise self._error("release already running")

    def __enter__(self):
        if self.remote_path and getattr(self.executor, "host", None):
            if not self._remote(_LOCK_ACQUIRE, str(self.lease_seconds), check=True).startswith("acquired:"):
                raise self._error("release already running")
            self._remote_acquired = True
        else:
            self._acquire_local()
        self._heartbeat_stop.clear()
        self._heartbeat_thread = threading.Thread(target=self._heartbeat, name="release-lock-heartbeat", daemon=True)
        self._heartbeat_thread.start()
        return self

    def __exit__(self, *_):
        self._heartbeat_stop.set()
        if self._heartbeat_thread:
            self._heartbeat_thread.join(timeout=2)
            self._heartbeat_thread = None
        if self._uncertain_command:
            return
        if self._remote_acquired:
            self._remote(_LOCK_RELEASE)
            self._remote_acquired = False
        elif self._local_acquired:
            try:
                if self._read_owner()["owner"] != self.owner_token:
                    return
            except ReleaseError:
                return
            self._discard_directory("releasing")
            self._local_acquired = False


def _fenced(name, label):
    def call(self, path, *args, **kwargs):
        with self._scope(f"{label}:{path}"):
            return getattr(self.delegate, name)(path, *args, **kwargs)
    return call


class LeaseCheckedExecutor:
    def __init__(self, lock, delegate):
        self.lock = lock
        self.delegate = delegate

    def __getattr__(self, name):
        return getattr(self.delegate, name)

    @contextmanager
    def _scope(self, command):
        lock = self.lock
        with lock.command_scope(command):
            owner_context = getattr(self.delegate, "owner_context", None)
            if callable(owner_context) and lock.remote_path and lock._command_id:
                with owner_context(f"{lock.remote_path}.d", lock.owner_token, lock._command_id):
                    yield
            else:
                yield

    def run(self, argv, *, check=True):
        with self._scope("run:" + (argv[0] if argv else "unknown")):
            return self.delegate.run(argv, check=check)

    def copy_tree(self, source, destination):
        command = f"copy:{destination}"
        if callable(getattr(self.delegate, "owner_context", None)):
            with self.lock.hold_scope(command):
                self.delegate.copy_tree(source, destination, launch_context=self._scope)
        else:
            with self._scope(command):
                self.delegate.copy_tree(source, destination)

    def tree_digest(self, root):
        with self._scope(f"tree-digest:{root}"):
            return self.delegate.tree_digest(root)

    write_file = _fenced("write_file", "write")
    file_digest = _fenced("file_digest", "file-digest")
    read_file = _fenced("read_file", "read")
    entry_digest = _fenced("entry_digest", "entry-digest")
    entry_exists = _fenced("entry_exists", "entry-exists")


def _merge(base, patch):
    merged = dict(base)
    for key, value in patch.items():
        nested = isinstance(value, dict) and isinstance(merged.get(key), dict)
        merged[key] = _merge(merged[key], value) if nested else value
    return merged


class RecordStore:
    """The frozen plan, its hash-chained journal and record.json, the state after the journal's last event."""

    def __init__(self, root: Path, release_id: str):
        self.directory = root / release_id
        self.plan_path = self.directory / "plan.json"
        self.record_path = self.directory / "record.json"
        self.events_path = self.directory / "events.jsonl"

    def create(self, plan: dict[str, Any]) -> dict[str, Any]:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        expected = plan["plan_digest"]  # before anything is frozen: a plan without a digest leaves no plan.json
        if self.plan_path.exists():
            frozen = self.plan()
            refuse(frozen.get("plan_digest") != expected,
                   f"frozen plan already exists with a different digest: {self.plan_path}")
            plan = frozen
        else:
            # Never redacted: the plan is executed, and its digest covers these exact values.
            atomic_json(self.plan_path, plan, redact_values=False)
        if self.record_path.exists():
            return self.load()
        record = {
            "schema_version": 1, "release_id": plan["release_id"], "installation": plan["installation"],
            "plan_digest": expected, "state": "planned", "approvals": {}, "steps": {}, "observations": [],
            "failures": [], "recovery": [], "cleanup": [], "last_event_digest": None, "event_count": 0,
        }
        atomic_json(self.record_path, record)
        return record

    def plan(self) -> dict[str, Any]:
        refuse(not self.plan_path.exists(), f"no frozen plan: {self.plan_path}")
        return json.loads(self.plan_path.read_text())

    def load(self) -> dict[str, Any]:
        refuse(not self.record_path.exists(), f"no release record: {self.record_path}")
        state = json.loads(self.record_path.read_text())
        refuse(state.get("plan_digest") != self.plan().get("plan_digest"),
               "release record is bound to a different frozen plan")
        recorded = int(state.get("event_count", 0))
        lines = self.events_path.read_text().splitlines() if self.events_path.exists() else []
        chain = None
        for number, line in enumerate(lines, 1):
            event = json.loads(line)
            event_digest = event.pop("event_digest", None)
            refuse(not event_digest or digest(event) != event_digest or event.get("previous_event_digest") != chain,
                   f"release event chain is corrupt: {self.events_path}:{number}")
            chain = event_digest
            # A crash can leave events that were flushed but are not in the snapshot yet.
            if number > recorded:
                state = {**_merge(state, event.get("record_patch", {})), "last_event_digest": chain, "event_count": number}
        refuse(lines and state.get("last_event_digest") != chain,
               f"release snapshot does not match event chain: {self.record_path}")
        return state

    def append(self, event_type: str, *, record_patch: dict[str, Any] | None = None, **data: Any) -> dict[str, Any]:
        state = self.load()
        event = {
            "schema_version": 1,
            "event_type": event_type,
            "record_patch": redact(record_patch or {}),
            "data": redact(data),
            "previous_event_digest": state.get("last_event_digest"),
            "created_at": time.time(),
        }
        event["event_digest"] = digest(event)
        with self.events_path.open("ab") as stream:
            stream.write(canonical(event))
            stream.flush()
            os.fsync(stream.fileno())
        state = {**_merge(state, event["record_patch"]), "last_event_digest": event["event_digest"],
                 "event_count": int(state.get("event_count", 0)) + 1}
        atomic_json(self.record_path, state)
        return state

    def _step(self, event_type, state, step_id, known, outcome, **patch):
        steps = {step_id: {**known, "status": state, **outcome}}
        return self.append(event_type, record_patch={"state": state, "steps": steps, **patch}, step_id=step_id)

    def step_started(self, step_id: str, *, before: Any) -> dict[str, Any]:
        return self._step("step_started", "running", step_id, {}, {"before": redact(before)})

    def step_finished(self, step_id: str, *, after: Any) -> dict[str, Any]:
        current = self.load().get("steps", {}).get(step_id, {})
        return self._step("step_finished", "succeeded", step_id, current, {"after": redact(after)})

    def step_failed(self, step_id: str, *, error: str, after: Any=None) -> dict[str, Any]:
        record = self.load()
        error, after = redact(error), redact(after)
        return self._step("step_failed", "failed", step_id, record.get("steps", {}).get(step_id, {}),
                          {"after": after, "error": error},
                          failures=record.get("failures", []) + [{"step_id": step_id, "error": error, "after": after}])

    def observation(self, value: Any) -> dict[str, Any]:
        value = redact(value)
        return self.append("observation", observation=value,
                           record_patch={"observations": self.load().get("observations", []) + [value]})

    def authorize(self, scope: str, evidence: dict[str, Any]) -> dict[str, Any]:
        plan = self.plan()
        refuse(evidence.get("plan_digest") != plan["plan_digest"],
               "authorization evidence does not bind the frozen plan")
        refuse(evidence.get("scope") != scope, f"authorization evidence scope is not {scope}")
        refuse(not evidence.get("evidence"), "authorization evidence must describe the owner instruction")
        return self.append("authorization", record_patch={"approvals": {scope: redact(evidence)}}, scope=scope)
