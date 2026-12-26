from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from qorqut.private_files import fsync_directory, require_private_directory, write_private_file
from qorqut_operations.contracts import DomainError

NAME = "whatsapp-personal"
EXTENSION_ID = "whatsapp"
PLATFORM = sys.platform
BINDING_V1 = {"version", "agent_id", "binary", "sha256", "socket"}
SEND_KEYS = {"socket", "secret_file", "account_ref"}
HEX64 = re.compile(r"[0-9a-f]{64}")
COPY_FOLDER = re.compile(r"[0-9a-f]{40}")
HELPER_TOO_OLD = ("WhatsApp is off: its helper on this computer is too old or missing, and this version of Qorqbot brings no "
                  "newer one.")
HELPER_NOT_PLACED = ("WhatsApp is off: Qorqbot couldn't put its current WhatsApp helper in place. Check the free disk space, "
                     "then try again.")
STILL_LINKED = " Your phone stays linked."


class HelperUnusable(DomainError):
    """The message is the owner's sentence; `reason` is for the log."""

    def __init__(self, message, reason):
        super().__init__("operation_unavailable", message)
        self.reason = reason


def private_path(instance: Path) -> Path:
    return instance / "private" / "extensions" / EXTENSION_ID


def make_private(instance: Path) -> Path:
    folder = private_path(instance)
    for level in (folder.parent.parent, folder.parent, folder):
        require_private_directory(level, create=True)
    return folder


def json_file(value) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode()


def replace_private(instance: Path, name: str, data: bytes) -> None:
    folder = make_private(instance)
    temporary = f".{name}.{secrets.token_hex(6)}"
    write_private_file(folder, temporary, data)
    os.replace(folder / temporary, folder / name)
    fsync_directory(folder)


def root_binding(instance: Path) -> Path:
    return private_path(instance) / "binding.json"


def send_secret_path(instance: Path) -> Path:
    return private_path(instance) / "send.key"


def setup_marker_path(instance: Path) -> Path:
    return private_path(instance) / "linking.json"


def unlinked_marker_path(instance: Path) -> Path:
    """Exists after WhatsApp dropped the device; the session row may outlive that, so it overrides `linked`."""
    return private_path(instance) / "unlinked"


def data_path(instance: Path) -> Path:
    return private_path(instance) / "data"


def outbox_path(instance: Path) -> Path:
    return data_path(instance) / "outbox"


def socket_path(instance: Path) -> Path:
    return instance / "run" / "wa" / "read.sock"


def send_socket_path(instance: Path) -> Path:
    return instance / "run" / "wa" / "send.sock"


def socket_limit() -> int:
    """sun_path bytes, the final NUL included."""
    return 104 if PLATFORM == "darwin" else 108


def socket_fits(path) -> bool:
    return len(os.fsencode(str(path))) < socket_limit()


def bundled_helper() -> Path:
    return Path(__file__).parent / "bin" / NAME


def usable(program: Path) -> bool:
    return program.is_file() and os.access(program, os.X_OK)


def regular_path(path: Path) -> bool:
    return path.is_absolute() and ".." not in path.parts and not any(p.is_symlink() for p in (path, *path.parents))


def helper(instance: Path) -> Path | None:
    bundled = bundled_helper()
    if usable(bundled):
        return bundled
    copies = [path for path in (instance / "runtime" / "connectors" / NAME).glob("*/" + NAME)
              if COPY_FOLDER.fullmatch(path.parent.name) and regular_path(path) and usable(path)]
    copies.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return next((path for path in copies
                 if hashlib.sha256(path.read_bytes()).hexdigest()[:40] == path.parent.name), None)


def private_binding(binding: Path) -> bool:
    if PLATFORM != "win32":
        return not binding.stat().st_mode & 0o077
    # Windows reports 0o666 for ordinary files, so the access rules are read instead.
    from qorqut_system import private_files
    return private_files.is_private(private_files.stat_entry(binding.parent, binding.name))


def linked(instance: Path) -> bool:
    store = data_path(instance) / "session.sqlite3"
    if unlinked_marker_path(instance).is_file() or not store.is_file() or store.is_symlink():
        return False
    try:
        with closing(sqlite3.connect(f"file:{quote(str(store))}?mode=rw", uri=True, timeout=5)) as db:
            return db.execute("SELECT 1 FROM whatsmeow_device LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError as problem:
        # A store held by the running helper must never read as "not set up".
        return "locked" in str(problem) or "busy" in str(problem)
    except sqlite3.Error:
        return False


def pending_send(value: dict, instance: Path) -> dict | None:
    """The send transport of a version 1 binding being finished, before its account reference is known."""
    secret = send_secret_path(instance)
    if value["version"] != 1 or not setup_marker_path(instance).is_file() or not secret.is_file():
        return None
    return {"socket": str(Path(value["socket"]).parent / "send.sock"), "secret_file": str(secret)}


def validate_binding(value, instance: Path) -> dict:
    runtime = Path("/run") / ("qorqut-wa-" + hashlib.sha256(str(instance).encode()).hexdigest()[:12])

    def accepted(path):
        return {str(path), str(runtime / path.name)}

    try:
        version = value["version"]
        keys = BINDING_V1 if version == 1 else BINDING_V1 | {"managed_send"}
        if version not in (1, 2) or set(value) != keys or str(UUID(value["agent_id"])) != value["agent_id"]:
            raise ValueError
        binary = Path(value["binary"])
        if (not regular_path(binary) or binary.name != NAME
                or binary.parent.parent != instance / "runtime/connectors" / NAME
                or not COPY_FOLDER.fullmatch(binary.parent.name) or not HEX64.fullmatch(value["sha256"])
                or value["socket"] not in accepted(socket_path(instance))):
            raise ValueError
        if version == 2:
            send = value["managed_send"]
            if (set(send) != SEND_KEYS or send["socket"] not in accepted(send_socket_path(instance))
                    or send["secret_file"] != str(send_secret_path(instance))
                    or not HEX64.fullmatch(send["account_ref"])):
                raise ValueError
    except (ValueError, TypeError, KeyError):
        raise DomainError("invalid_configuration", "Invalid personal WhatsApp installation binding") from None
    return value


def load_binding(instance: Path) -> dict | None:
    binding = root_binding(instance)
    if not regular_path(binding):
        raise DomainError("invalid_configuration", "Personal WhatsApp binding may not cross a symlink")
    if not binding.exists():
        return None
    try:
        if not private_binding(binding):
            raise ValueError
        return validate_binding(json.loads(binding.read_text()), instance)
    except (OSError, ValueError, TypeError):
        raise DomainError("invalid_configuration", "Personal WhatsApp binding must be private, valid JSON") from None


def managed_send(instance: Path) -> dict | None:
    value = load_binding(instance)
    if value is None or value["version"] != 2:
        return None
    return {"agent_id": value["agent_id"], **value["managed_send"]}


def launch(paths, data) -> tuple[dict | None, dict | None]:
    if data["role"]["id"] != "ordubashy" or data["scope"]["kind"] != "ecosystem":
        return None, None
    value = load_binding(paths.instance_root)
    if value is None or value["agent_id"] != data["agent_id"]:
        return None, None
    binary = Path(value["binary"])
    if not usable(binary):
        return {"prepared": False, "reason": "reader_not_installed"}, None
    if not linked(paths.instance_root):
        return {"prepared": False, "reason": "not_linked"}, None
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != value["sha256"]:
            raise DomainError("invalid_configuration",
                              "Personal WhatsApp binary failed its installation integrity check")
    return {"prepared": True}, {"command": str(binary)}
