"""Download and request a released Qorqbot update from the owner's dashboard."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files
from qorqut_system.errors import PrivateFileError

from qorqut import account


_VERSION = r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?"
_PLATFORM = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]*\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_STEPS = ("stop", "unpack", "check", "switch", "setup", "backup", "database", "instructions", "agents", "verify", "start")
_STEP_STATES = {"pending", "running", "done", "failed", "skipped"}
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
              "phase": "idle", "progress": None, "received": 0, "size": None, "message": None, "last": None}
    if not supported:
        return result
    _sweep(root, installed, platform)
    result["last"] = _last(root)
    if _ready(root, available, platform):
        result["phase"] = "ready"
    return result
