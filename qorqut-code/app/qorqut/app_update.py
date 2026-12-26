"""Download and request a released Qorqbot update from the owner's dashboard."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import tarfile
import threading
import urllib.error
import urllib.parse
import urllib.request

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files
from qorqut_system.errors import PrivateFileError

from qorqut import account


_VERSION = r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?"
_PLATFORM = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]*\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_STEPS = ("stop", "unpack", "check", "switch", "setup", "backup", "database", "instructions", "agents", "verify", "start")
_STEP_STATES = {"pending", "running", "done", "failed", "skipped"}
_BASE = "https://github.com/49-Agents/qorqbot/releases/download"
_NETWORK_ERROR = "The download did not finish. Check the internet connection and try again."
_MAX_ARCHIVE = 2 * 1024 ** 3
_MAX_SUMS = 64 * 1024
_MAX_PAYLOAD = 32 * 1024 ** 2
_CHUNK = 256 * 1024
_lock = threading.RLock()
_swept: set[Path] = set()
_job = None


def _installation(environ):
    env = os.environ if environ is None else environ
    value = env.get("QORQUT_FOLDER_ROOT")
    root = Path(value) if isinstance(value, str) and value and Path(value).is_absolute() else None
    payload = None
    if root is not None:
        try:
            payload = json.loads((root / "runtime" / "PAYLOAD.json").read_text())
        except (OSError, ValueError, UnicodeError):
            pass
    payload = payload if isinstance(payload, dict) else {}
    installed = payload.get("version")
    platform = payload.get("platform") or "ubuntu24-x86_64"
    supported = (env.get("QORQBOT_IN_APP_UPDATE") == "1" and root is not None
                 and isinstance(installed, str) and account._version_key(installed) is not None)
    return root, installed, platform, supported


def _downloads(root, *, create=False):
    updates = root / ".updates"
    private_files.require_private_directory(updates, create=create)
    return private_files.require_private_directory(updates / "downloads", create=create)


def _archive_name(version, platform):
    if not isinstance(version, str) or re.fullmatch(_VERSION, version) is None:
        return None
    if not isinstance(platform, str) or _PLATFORM.fullmatch(platform) is None:
        return None
    return f"qorqbot-{version}-{platform}.tar.gz"


def _sweep(root, installed, platform):
    """Remove interrupted downloads and releases no newer than this installation."""
    with _lock:
        if root in _swept:
            return
        try:
            directory = _downloads(root, create=True)
            platforms = {"ubuntu24-x86_64", "macos14-arm64"}
            if isinstance(platform, str) and _PLATFORM.fullmatch(platform):
                platforms.add(platform)
            suffixes = "|".join(re.escape(item) for item in sorted(platforms, key=len, reverse=True))
            archive = re.compile(rf"qorqbot-({_VERSION})-(?:{suffixes})\.tar\.gz\Z")
            for entry in directory.iterdir():
                match = archive.fullmatch(entry.name)
                if entry.name.endswith(".part"):
                    entry.unlink(missing_ok=True)
                elif match and account._version_key(match.group(1)) <= account._version_key(installed):
                    entry.unlink(missing_ok=True)
                    (directory / (entry.name + ".json")).unlink(missing_ok=True)
        except (OSError, PrivateFileError):
            return
        _swept.add(root)


def _ready(root, available, platform):
    if not available:
        return None
    name = _archive_name(available.get("version"), platform)
    if name is None:
        return None
    try:
        directory = _downloads(root)
        archive = directory / name
        metadata = directory / (name + ".json")
        if archive.is_symlink() or not archive.is_file() or metadata.is_symlink() or not metadata.is_file():
            return None
        record = json.loads(metadata.read_text())
        if (not isinstance(record, dict) or set(record) != {"format", "version", "platform", "sha256"}
                or type(record["format"]) is not int or record["format"] != 1
                or record["version"] != available["version"] or record["platform"] != platform
                or not isinstance(record["sha256"], str) or not _SHA256.fullmatch(record["sha256"])):
            return None
        return archive, record
    except (OSError, ValueError, UnicodeError, PrivateFileError):
        return None


def _last(root):
    try:
        record = json.loads((root / ".run" / "update-progress.json").read_text())
        fields = {"format", "from", "version", "state", "message", "started_at", "finished_at", "steps"}
        if not isinstance(record, dict) or set(record) != fields or type(record["format"]) is not int or record["format"] != 1:
            return None
        if record["state"] not in {"done", "failed"}:
            return None
        if (not isinstance(record["from"], str) or account._version_key(record["from"]) is None
                or not isinstance(record["version"], str) or account._version_key(record["version"]) is None
                or not isinstance(record["started_at"], str) or not record["started_at"]
                or not isinstance(record["finished_at"], str) or not record["finished_at"]
                or (record["message"] is not None and not isinstance(record["message"], str))):
            return None
        steps = record["steps"]
        if not isinstance(steps, list) or len(steps) != len(_STEPS):
            return None
        for expected, step in zip(_STEPS, steps):
            if (not isinstance(step, dict) or set(step) != {"id", "state"} or step["id"] != expected
                    or step["state"] not in _STEP_STATES):
                return None
        return {"version": record["version"], "from": record["from"], "ok": record["state"] == "done",
                "message": record["message"], "at": record["finished_at"], "steps": steps}
    except (OSError, ValueError, TypeError, UnicodeError):
        return None


def view(runtime_directory, environ=None):
    """Return the current download and the last completed update."""
    root, installed, platform, supported = _installation(environ)
    available = account.update_view(environ)
    result = {"supported": bool(supported), "installed": installed, "available": available,
              "checked": account.release_check(),
              "phase": "idle", "progress": None, "received": 0, "size": None, "message": None, "last": None}
    if not supported:
        return result
    _sweep(root, installed, platform)
    result["last"] = _last(root)
    with _lock:
        job = _job if _job is not None and _job["root"] == root else None
        snapshot = dict(job) if job is not None else None
    if snapshot and snapshot["phase"] in {"downloading", "verifying"}:
        result.update(phase=snapshot["phase"], progress=snapshot["progress"], received=snapshot["received"],
                      size=snapshot["size"])
    elif snapshot and snapshot["phase"] == "restarting":
        result["phase"] = "restarting"
    elif _ready(root, available, platform):
        result["phase"] = "ready"
    elif snapshot and snapshot["phase"] == "failed":
        result.update(phase="failed", message=snapshot["message"])
    return result


class _Cancelled(Exception):
    pass


class _Problem(Exception):
    pass


def _redirect_allowed(url, override=None):
    """Whether an address is permitted for this download, including a redirect target."""
    try:
        target = urllib.parse.urlsplit(url)
        host = target.hostname
        if not host or target.username is not None or target.password is not None or target.port is not None and not 1 <= target.port <= 65535:
            return False
        if override is not None:
            base = urllib.parse.urlsplit(override)
            if not base.hostname or base.username is not None or base.password is not None or host != base.hostname:
                return False
            return target.scheme == "https" or (target.scheme == "http" and host in {"127.0.0.1", "localhost"})
        return target.scheme == "https" and (host == "github.com" or host.endswith(".githubusercontent.com"))
    except ValueError:
        return False


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, override, cancel):
        super().__init__()
        self.override = override
        self.cancel = cancel

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if self.cancel.is_set():
            raise _Cancelled()
        count = getattr(request, "_update_redirects", 0)
        if count >= 5 or not _redirect_allowed(newurl, self.override):
            raise urllib.error.URLError("Update redirect refused")
        redirected = super().redirect_request(request, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected._update_redirects = count + 1
        return redirected


def _proxy_handler(override):
    if override and urllib.parse.urlsplit(override).hostname in {"127.0.0.1", "localhost"}:
        return urllib.request.ProxyHandler({})
    return urllib.request.ProxyHandler()


@contextmanager
def _response(url, override, job):
    if job["cancel"].is_set():
        raise _Cancelled()
    if not _redirect_allowed(url, override):
        raise urllib.error.URLError("Update address refused")
    opener = urllib.request.build_opener(_proxy_handler(override), _Redirects(override, job["cancel"]))
    request = urllib.request.Request(url, headers={"User-Agent": "Qorqbot", "Accept-Encoding": "identity"})
    with opener.open(request, timeout=30) as response:
        with _lock:
            job["response"] = response
        try:
            if job["cancel"].is_set():
                raise _Cancelled()
            yield response
        finally:
            with _lock:
                job["response"] = None


def _read(response, size, job):
    if job["cancel"].is_set():
        raise _Cancelled()
    chunk = response.read1(size) if hasattr(response, "read1") else response.read(size)
    if job["cancel"].is_set():
        raise _Cancelled()
    return chunk


def _expected_sum(url, name, override, job):
    data = bytearray()
    with _response(url, override, job) as response:
        while True:
            chunk = _read(response, _MAX_SUMS + 1 - len(data), job)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > _MAX_SUMS:
                raise _Problem("The release details could not be checked.")
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeError:
        raise _Problem("The release details could not be checked.") from None
    for line in lines:
        match = re.fullmatch(r"([0-9A-Fa-f]{64})[ \t]+\*?(.+)", line)
        if match and match.group(2) == name:
            return match.group(1).lower()
    raise _Problem("This release has no package for this computer.")


def _check_space(directory, size):
    needed = max(2 * 1024 ** 3, 6 * size)
    free = shutil.disk_usage(directory).free
    if free < needed:
        gb = (needed + 1024 ** 3 - 1) // (1024 ** 3)
        raise _Problem(f"There is not enough free disk space for this update. It needs about {gb} GB free.")


def _save_download(url, part, override, job):
    with _response(url, override, job) as response:
        raw_size = response.headers.get("Content-Length")
        if raw_size is None or not raw_size.isdecimal() or int(raw_size) < 1:
            raise _Problem("The download size could not be checked.")
        size = int(raw_size)
        if size > _MAX_ARCHIVE:
            raise _Problem("The download is too large.")
        _check_space(part.parent, size)
        with _lock:
            job["size"] = size
        try:
            part.unlink(missing_ok=True)
            descriptor = private_files.create_file(part.parent, part.name, mode=0o600)
            private_files.set_private(descriptor, mode=0o600)
            output = os.fdopen(descriptor, "wb")
        except (OSError, PrivateFileError):
            raise _Problem("The download could not be saved.") from None
        with output:
            received = 0
            while True:
                chunk = _read(response, _CHUNK, job)
                if not chunk:
                    break
                received += len(chunk)
                if received > size or received > _MAX_ARCHIVE:
                    raise _Problem("The download is larger than expected.")
                try:
                    output.write(chunk)
                except OSError:
                    raise _Problem("The download could not be saved.") from None
                with _lock:
                    job["received"] = received
                    job["progress"] = min(99, received * 100 // size)
            if received != size:
                raise _Problem(_NETWORK_ERROR)
            try:
                output.flush()
                os.fsync(output.fileno())
            except OSError:
                raise _Problem("The download could not be saved.") from None


def _verify(part, expected, version, platform):
    try:
        with part.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != expected:
            raise _Problem("The download did not match its expected checksum.")
        with tarfile.open(part, "r:gz") as package:
            try:
                member = package.getmember("qorqbot/runtime/PAYLOAD.json")
            except KeyError:
                raise _Problem("The download is missing its version details.") from None
            if not member.isfile() or member.size > _MAX_PAYLOAD:
                raise _Problem("The download's version details could not be checked.")
            with package.extractfile(member) as stream:
                payload = json.loads(stream.read(_MAX_PAYLOAD + 1))
        if not isinstance(payload, dict) or type(payload.get("format")) is not int or payload["format"] != 1:
            raise _Problem("The download's version details could not be checked.")
        if payload.get("version") != version:
            raise _Problem("The download has a different version.")
        if payload.get("platform") != platform:
            raise _Problem("The download is for a different computer.")
    except _Problem:
        raise
    except (OSError, ValueError, TypeError, UnicodeError, tarfile.TarError, EOFError):
        raise _Problem("The download could not be checked.") from None


def _run_download(root, version, platform, override, job):
    directory = part = archive = None
    placed = False
    outcome, message = "ready", None
    try:
        directory = _downloads(root, create=True)
        name = _archive_name(version, platform)
        if name is None:
            raise _Problem("This release has no package for this computer.")
        part, archive = directory / (name + ".part"), directory / name
        base = (override or _BASE).rstrip("/") + "/v" + version
        expected = _expected_sum(base + "/SHA256SUMS", name, override, job)
        _check_space(directory, 0)
        _save_download(base + "/" + name, part, override, job)
        with _lock:
            if job["cancel"].is_set():
                raise _Cancelled()
            job.update(phase="verifying", progress=None)
        _verify(part, expected, version, platform)
        os.replace(part, archive)
        placed = True
        record = {"format": 1, "version": version, "platform": platform, "sha256": expected}
        private_files.replace_entry(directory, name + ".json", json.dumps(record).encode(), mode=0o600)
    except _Cancelled:
        outcome = "idle"
    except _Problem as error:
        outcome, message = "failed", str(error)
    except (OSError, urllib.error.URLError, TimeoutError, PrivateFileError):
        outcome, message = ("idle", None) if job["cancel"].is_set() else ("failed", _NETWORK_ERROR)
    except Exception:
        outcome, message = "failed", "The download could not be checked."
    finally:
        if part is not None:
            try:
                part.unlink(missing_ok=True)
                if placed and outcome != "ready":
                    archive.unlink(missing_ok=True)
                    (directory / (archive.name + ".json")).unlink(missing_ok=True)
            except OSError:
                pass
        with _lock:
            if job["cancel"].is_set() and job["phase"] == "downloading":
                outcome, message = "idle", None
            job.update(phase=outcome, message=message)


def _interrupt(response):
    try:
        response.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    except (AttributeError, OSError):
        pass


def _restart(root, available, platform):
    global _job
    from qorqut.service import restart

    request_file = root / ".run" / "update-request.json"
    try:
        port_text = (root / ".run" / "port").read_text().strip()
        if re.fullmatch(r"[0-9]+", port_text) is None:
            raise ValueError()
        port = int(port_text)
        if not 1024 <= port <= 65535:
            raise ValueError()
    except (OSError, ValueError, UnicodeError):
        raise DomainError("validation_error", "Qorqbot cannot restart itself here.") from None

    ready = _ready(root, available, platform)
    if ready is None:
        raise DomainError("validation_error", "There is no update to install now.")
    archive, record = ready
    try:
        with archive.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        actual = None
    if actual != record["sha256"]:
        archive.unlink(missing_ok=True)
        (archive.parent / (archive.name + ".json")).unlink(missing_ok=True)
        message = "The downloaded update is damaged. Download it again."
        _job = {"root": root, "phase": "failed", "message": message}
        raise DomainError("validation_error", message)

    try:
        (root / ".run" / "update-progress.json").unlink(missing_ok=True)
    except OSError:
        raise DomainError("validation_error", "Qorqbot cannot restart itself here.") from None

    try:
        directory = private_files.require_private_directory(root / ".run")
        request = {"format": 1, "version": record["version"], "archive": str(archive.resolve(strict=True)),
                   "sha256": record["sha256"], "port": port}
        private_files.replace_entry(directory, request_file.name, json.dumps(request).encode(), mode=0o600)
    except (OSError, PrivateFileError):
        raise DomainError("validation_error", "Qorqbot cannot restart itself here.") from None
    _job = {"root": root, "phase": "restarting"}
    if not restart.request_restart("app update"):
        request_file.unlink(missing_ok=True)
        _job = {"root": root, "phase": "ready"}
        raise DomainError("validation_error", "Qorqbot cannot restart itself here.")


def act(runtime_directory, action, environ=None):
    """Apply an owner's update action and return its new state."""
    global _job
    root, _, platform, supported = _installation(environ)
    if action == "check" and supported:
        account.check_release_now(environ)      # outside the lock: it waits for the network
        return view(runtime_directory, environ)
    with _lock:
        current = view(runtime_directory, environ)
        if not supported:
            raise DomainError("validation_error", "Qorqbot cannot update itself here.")
        if action == "download":
            if current["phase"] not in {"idle", "failed"} or not current["available"]:
                raise DomainError("validation_error", "There is no update to download now.")
            env = os.environ if environ is None else environ
            job = {"root": root, "phase": "downloading", "progress": 0, "received": 0, "size": None,
                   "message": None, "cancel": threading.Event(), "response": None}
            job["thread"] = threading.Thread(target=_run_download, daemon=True, name="qorqbot-update-download",
                                             args=(root, current["available"]["version"], platform,
                                                   env.get("QORQBOT_UPDATE_BASE"), job))
            _job = job
            job["thread"].start()
        elif action == "cancel":
            if current["phase"] != "downloading":
                raise DomainError("validation_error", "There is no download to cancel now.")
            job = _job
            job["cancel"].set()
            response = job["response"]
        elif action == "restart":
            if current["phase"] != "ready":
                raise DomainError("validation_error", "There is no update to install now.")
            _restart(root, current["available"], platform)
        elif action == "dismiss":
            try:
                (root / ".run" / "update-progress.json").unlink(missing_ok=True)
            except OSError:
                raise DomainError("validation_error", "The update result could not be removed.") from None
        else:
            raise DomainError("validation_error", "Choose a valid update action.")
    if action == "cancel":
        if response is not None:
            _interrupt(response)
        job["thread"].join()
    return view(runtime_directory, environ)
