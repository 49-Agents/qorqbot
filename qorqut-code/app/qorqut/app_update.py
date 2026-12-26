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
# the step ids the updater writes to update-progress.json, in order
_STEPS = ("stop", "unpack", "check", "switch", "setup", "backup", "database", "instructions", "agents", "verify",
          "start")
_STEP_STATES = {"pending", "running", "done", "failed", "skipped"}
_LOCAL = {"127.0.0.1", "localhost"}
_BASE = "https://github.com/49-Agents/qorqbot/releases/download"
_NETWORK_ERROR = "The download did not finish. Check the internet connection and try again."
_UNCHECKED = "The download could not be checked."
_NO_PACKAGE = "This release has no package for this computer."
_MAX_ARCHIVE = 2 * 1024 ** 3
_MAX_SUMS = 64 * 1024
_MAX_PAYLOAD = 32 * 1024 ** 2
_CHUNK = 256 * 1024
_lock = threading.RLock()
_swept: set[Path] = set()
_job = None


class _Cancelled(Exception):
    pass


class _Problem(Exception):
    pass


def _json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _installation(environ):
    """(folder root, installed version, platform, whether the app can update itself)."""
    env = os.environ if environ is None else environ
    value = env.get("QORQUT_FOLDER_ROOT")
    root = Path(value) if isinstance(value, str) and value and Path(value).is_absolute() else None
    payload = _json(root / "runtime" / "PAYLOAD.json") if root else None
    payload = payload if isinstance(payload, dict) else {}
    installed = payload.get("version")
    supported = (env.get("QORQBOT_IN_APP_UPDATE") == "1" and root is not None and isinstance(installed, str)
                 and account._version_key(installed) is not None)
    return root, installed, payload.get("platform") or "ubuntu24-x86_64", supported


def _downloads(root, *, create=False):
    updates = root / ".updates"
    private_files.require_private_directory(updates, create=create)
    return private_files.require_private_directory(updates / "downloads", create=create)


def _archive_name(version, platform):
    if (isinstance(version, str) and isinstance(platform, str) and re.fullmatch(_VERSION, version)
            and _PLATFORM.fullmatch(platform)):
        return f"qorqbot-{version}-{platform}.tar.gz"
    return None


def _discard(archive):
    for path in (archive, archive.with_name(archive.name + ".json")):
        path.unlink(missing_ok=True)


def _sweep(root, installed, platform):
    with _lock:
        if root in _swept:
            return
        platforms = {"ubuntu24-x86_64", "macos14-arm64"}
        if isinstance(platform, str) and _PLATFORM.fullmatch(platform):
            platforms.add(platform)
        suffixes = "|".join(map(re.escape, sorted(platforms, key=len, reverse=True)))
        try:
            for entry in _downloads(root, create=True).iterdir():
                release = re.fullmatch(rf"qorqbot-({_VERSION})-(?:{suffixes})\.tar\.gz", entry.name)
                if entry.name.endswith(".part"):
                    entry.unlink(missing_ok=True)
                elif release and account._version_key(release[1]) <= account._version_key(installed):
                    _discard(entry)
        except (OSError, PrivateFileError):
            return
        _swept.add(root)


def _ready(root, available, platform):
    """(archive, its record) of a finished download of `available`, else None."""
    name = _archive_name(available.get("version"), platform) if available else None
    if name is None:
        return None
    try:
        archive = _downloads(root) / name
        metadata = archive.with_name(name + ".json")
        if archive.is_symlink() or not archive.is_file() or metadata.is_symlink() or not metadata.is_file():
            return None
        record = json.loads(metadata.read_text())
        expected = {"format": 1, "version": available["version"], "platform": platform}
        if (isinstance(record, dict) and set(record) == {*expected, "sha256"} and type(record["format"]) is int
                and all(record[key] == value for key, value in expected.items())
                and isinstance(record["sha256"], str) and re.fullmatch("[0-9a-f]{64}", record["sha256"])):
            return archive, record
    except (OSError, ValueError, PrivateFileError):
        pass
    return None


def _last(root):
    record = _json(root / ".run" / "update-progress.json")
    keys = {"format", "from", "version", "state", "message", "started_at", "finished_at", "steps"}
    try:
        if not (isinstance(record, dict) and set(record) == keys
                and type(record["format"]) is int and record["format"] == 1 and record["state"] in ("done", "failed")
                and all(isinstance(record[key], str) and account._version_key(record[key]) is not None
                        for key in ("from", "version"))
                and all(isinstance(record[key], str) and record[key] for key in ("started_at", "finished_at"))
                and isinstance(record["message"], str | None)):
            return None
        steps = record["steps"]
        if not (isinstance(steps, list) and len(steps) == len(_STEPS) and all(
                isinstance(step, dict) and set(step) == {"id", "state"} and step["id"] == name
                and step["state"] in _STEP_STATES for name, step in zip(_STEPS, steps))):
            return None
    except TypeError:
        return None
    return {"version": record["version"], "from": record["from"], "ok": record["state"] == "done",
            "message": record["message"], "at": record["finished_at"], "steps": steps}


def view(runtime_directory, environ=None):
    root, installed, platform, supported = _installation(environ)
    available = account.update_view(environ)
    result = {"supported": bool(supported), "installed": installed, "available": available,
              "checked": account.release_check(), "phase": "idle", "progress": None, "received": 0, "size": None,
              "message": None, "last": None}
    if not supported:
        return result
    _sweep(root, installed, platform)
    result["last"] = _last(root)
    with _lock:
        job = dict(_job) if _job is not None and _job["root"] == root else {}
    phase = job.get("phase")
    if phase in ("downloading", "verifying"):
        result.update({key: job[key] for key in ("phase", "progress", "received", "size")})
    elif phase == "restarting":
        result["phase"] = phase
    elif _ready(root, available, platform):
        result["phase"] = "ready"
    elif phase == "failed":
        result.update(phase=phase, message=job["message"])
    return result


def _redirect_allowed(url, override=None):
    """Also checks the first address: GitHub over https, or only the override's host (http only when local)."""
    try:
        target = urllib.parse.urlsplit(url)
        host = target.hostname
        if not host or target.username is not None or target.password is not None or target.port == 0:
            return False
        if override is None:
            return target.scheme == "https" and (host == "github.com" or host.endswith(".githubusercontent.com"))
        base = urllib.parse.urlsplit(override)
        return (base.username is None and base.password is None and host == base.hostname
                and (target.scheme == "https" or target.scheme == "http" and host in _LOCAL))
    except ValueError:
        return False


def _stop_if(cancel):
    if cancel.is_set():
        raise _Cancelled()


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, override, cancel):
        self.override, self.cancel = override, cancel

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        _stop_if(self.cancel)
        count = getattr(request, "_update_redirects", 0)
        if count >= 5 or not _redirect_allowed(newurl, self.override):
            raise urllib.error.URLError("Update redirect refused")
        following = super().redirect_request(request, fp, code, msg, headers, newurl)
        if following is not None:
            following._update_redirects = count + 1
        return following


def _proxy_handler(override):
    if override and urllib.parse.urlsplit(override).hostname in _LOCAL:
        return urllib.request.ProxyHandler({})
    return urllib.request.ProxyHandler()


@contextmanager
def _response(url, override, job):
    """The open response, also kept in the job so that cancelling can cut it off."""
    _stop_if(job["cancel"])
    if not _redirect_allowed(url, override):
        raise urllib.error.URLError("Update address refused")
    opener = urllib.request.build_opener(_proxy_handler(override), _Redirects(override, job["cancel"]))
    request = urllib.request.Request(url, headers={"User-Agent": "Qorqbot", "Accept-Encoding": "identity"})
    with opener.open(request, timeout=30) as response:
        with _lock:
            job["response"] = response
        try:
            _stop_if(job["cancel"])
            yield response
        finally:
            with _lock:
                job["response"] = None


def _chunks(response, job, size):
    read = response.read1 if hasattr(response, "read1") else response.read
    while True:
        _stop_if(job["cancel"])
        chunk = read(size)
        _stop_if(job["cancel"])
        if not chunk:
            return
        yield chunk


def _expected_sum(url, name, override, job):
    unchecked = "The release details could not be checked."
    data = bytearray()
    with _response(url, override, job) as response:
        for chunk in _chunks(response, job, _MAX_SUMS + 1):
            data += chunk
            if len(data) > _MAX_SUMS:
                raise _Problem(unchecked)
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeError:
        raise _Problem(unchecked) from None
    for line in lines:
        entry = re.fullmatch(r"([0-9A-Fa-f]{64})[ \t]+\*?(.+)", line)
        if entry and entry[2] == name:
            return entry[1].lower()
    raise _Problem(_NO_PACKAGE)


def _check_space(directory, size):
    needed = max(2 * 1024 ** 3, 6 * size)
    if shutil.disk_usage(directory).free < needed:
        raise _Problem("There is not enough free disk space for this update. "
                       f"It needs about {-(-needed // 1024 ** 3)} GB free.")


@contextmanager
def _saving():
    try:
        yield
    except (OSError, PrivateFileError):
        raise _Problem("The download could not be saved.") from None


def _save_download(url, part, override, job):
    with _response(url, override, job) as response:
        length = response.headers.get("Content-Length")
        if length is None or not length.isdecimal() or int(length) < 1:
            raise _Problem("The download size could not be checked.")
        size = int(length)
        if size > _MAX_ARCHIVE:
            raise _Problem("The download is too large.")
        _check_space(part.parent, size)
        with _lock:
            job["size"] = size
        with _saving():
            part.unlink(missing_ok=True)
            descriptor = private_files.create_file(part.parent, part.name, mode=0o600)
            private_files.set_private(descriptor, mode=0o600)
            output = os.fdopen(descriptor, "wb")
        with output:
            received = 0
            for chunk in _chunks(response, job, _CHUNK):
                received += len(chunk)
                if received > size:
                    raise _Problem("The download is larger than expected.")
                with _saving():
                    output.write(chunk)
                with _lock:
                    job.update(received=received, progress=min(99, received * 100 // size))
            if received != size:
                raise _Problem(_NETWORK_ERROR)
            with _saving():
                output.flush()
                os.fsync(output.fileno())


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _verify(part, expected, version, platform):
    try:
        if _digest(part) != expected:
            raise _Problem("The download did not match its expected checksum.")
        payload = None
        with tarfile.open(part, "r:gz") as package:
            try:
                member = package.getmember("qorqbot/runtime/PAYLOAD.json")
            except KeyError:
                raise _Problem("The download is missing its version details.") from None
            if member.isfile() and member.size <= _MAX_PAYLOAD:
                with package.extractfile(member) as stream:
                    payload = json.loads(stream.read(_MAX_PAYLOAD + 1))
        if not isinstance(payload, dict) or type(payload.get("format")) is not int or payload["format"] != 1:
            raise _Problem("The download's version details could not be checked.")
        if payload.get("version") != version:
            raise _Problem("The download has a different version.")
        if payload.get("platform") != platform:
            raise _Problem("The download is for a different computer.")
    except (OSError, ValueError, TypeError, tarfile.TarError, EOFError):
        raise _Problem(_UNCHECKED) from None


def _run_download(root, version, platform, override, job):
    part = archive = None
    placed, outcome, message = False, "ready", None
    try:
        directory = _downloads(root, create=True)
        name = _archive_name(version, platform)
        if name is None:
            raise _Problem(_NO_PACKAGE)
        part, archive = directory / (name + ".part"), directory / name
        base = (override or _BASE).rstrip("/") + "/v" + version
        expected = _expected_sum(base + "/SHA256SUMS", name, override, job)
        _check_space(directory, 0)
        _save_download(f"{base}/{name}", part, override, job)
        with _lock:
            _stop_if(job["cancel"])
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
    except (OSError, PrivateFileError):  # includes URLError and timeouts, also those a cancel causes
        outcome, message = ("idle", None) if job["cancel"].is_set() else ("failed", _NETWORK_ERROR)
    except Exception:
        outcome, message = "failed", _UNCHECKED
    finally:
        if part is not None:
            try:
                part.unlink(missing_ok=True)
                if placed and outcome != "ready":
                    _discard(archive)
            except OSError:
                pass
        with _lock:
            if job["cancel"].is_set() and job["phase"] == "downloading":
                outcome, message = "idle", None
            job.update(phase=outcome, message=message)


def _restart(root, available, platform):
    global _job
    from qorqut.service import restart

    cannot = DomainError("validation_error", "Qorqbot cannot restart itself here.")
    run = root / ".run"
    try:
        text = (run / "port").read_text().strip()
        port = int(text) if re.fullmatch("[0-9]+", text) else 0
    except (OSError, ValueError):
        port = 0
    if not 1024 <= port <= 65535:
        raise cannot
    ready = _ready(root, available, platform)
    if ready is None:
        raise DomainError("validation_error", "There is no update to install now.")
    archive, record = ready
    try:
        actual = _digest(archive)
    except OSError:
        actual = None
    if actual != record["sha256"]:
        _discard(archive)
        message = "The downloaded update is damaged. Download it again."
        _job = {"root": root, "phase": "failed", "message": message}
        raise DomainError("validation_error", message)
    request_file = run / "update-request.json"
    try:
        (run / "update-progress.json").unlink(missing_ok=True)
        directory = private_files.require_private_directory(run)
        request = {"format": 1, "version": record["version"], "archive": str(archive.resolve(strict=True)),
                   "sha256": record["sha256"], "port": port}
        private_files.replace_entry(directory, request_file.name, json.dumps(request).encode(), mode=0o600)
    except (OSError, PrivateFileError):
        raise cannot from None
    _job = {"root": root, "phase": "restarting"}
    if not restart.request_restart("app update"):
        request_file.unlink(missing_ok=True)
        _job = {"root": root, "phase": "ready"}
        raise cannot


def act(runtime_directory, action, environ=None):
    global _job
    root, _, platform, supported = _installation(environ)
    if action == "check" and supported:
        account.check_release_now(environ)  # outside the lock: it waits for the network
        return view(runtime_directory, environ)
    with _lock:
        current = view(runtime_directory, environ)
        if not supported:
            raise DomainError("validation_error", "Qorqbot cannot update itself here.")
        if action == "download":
            if current["phase"] not in ("idle", "failed") or not current["available"]:
                raise DomainError("validation_error", "There is no update to download now.")
            override = (os.environ if environ is None else environ).get("QORQBOT_UPDATE_BASE")
            job = {"root": root, "phase": "downloading", "progress": 0, "received": 0, "size": None,
                   "message": None, "cancel": threading.Event(), "response": None}
            job["thread"] = threading.Thread(
                target=_run_download, daemon=True, name="qorqbot-update-download",
                args=(root, current["available"]["version"], platform, override, job))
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
            try:
                response.fp.raw._sock.shutdown(socket.SHUT_RDWR)  # wakes a read blocked on the socket
            except (AttributeError, OSError):
                pass
        job["thread"].join()
    return view(runtime_directory, environ)
