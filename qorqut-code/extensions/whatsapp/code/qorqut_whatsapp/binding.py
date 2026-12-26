"""The installation's binding of the personal WhatsApp connector to one global Ordubashy UUID, and where its private
files are.

Everything private lives in the extension's own private folder, ``private/extensions/whatsapp/`` (the contract's rule 10):
the binding (``binding.json``), the managed-send secret (``send.key``), the unfinished-setup marker (``linking.json``) and
the helper's data folder (``data/``: the linked-device session, the message index and the pairing files). This module
prepares the helper's launch. It never reads session keys, pairs a phone, contacts WhatsApp, or grants another role access
because it has a similar name; ``linked`` only asks the session store whether a device row exists.
A version 2 binding additionally records the managed-send transport (its private socket, secret file and frozen opaque
account reference). That transport is never part of what an agent reaches: reading is the host's ``whatsapp_read`` and
sending exists solely as the owner-approved ``whatsapp_send`` Signoff operation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import quote
from uuid import UUID

from qorqut.private_files import require_private_directory
from qorqut_operations.contracts import DomainError

NAME = "whatsapp-personal"
EXTENSION_ID = "whatsapp"
HELPER_TOO_OLD = ("WhatsApp is off: its helper on this computer is too old or missing, and this version of Qorqbot brings no "
                  "newer one.")
HELPER_NOT_PLACED = ("WhatsApp is off: Qorqbot couldn't put its current WhatsApp helper in place. Check the free disk space, "
                     "then try again.")
STILL_LINKED = " Your phone stays linked."


class HelperUnusable(DomainError):
    """There is no helper this version can start. The message is the owner's sentence, ``reason`` is for the log."""

    def __init__(self, message, reason):
        super().__init__("operation_unavailable", message)
        self.reason = reason



def runtime_name(instance: Path) -> str:
    return "qorqut-wa-" + hashlib.sha256(str(instance).encode()).hexdigest()[:12]


def socket_path(instance: Path) -> Path:
    return instance / "run" / "wa" / "read.sock"


def send_socket_path(instance: Path) -> Path:
    return instance / "run" / "wa" / "send.sock"


def private_path(instance: Path) -> Path:
    """The extension's private folder (``qorqut.extension_private`` makes the same one)."""
    return instance / "private" / "extensions" / EXTENSION_ID


def make_private(instance: Path) -> Path:
    """The extension's private folder, made with each level private (0700) when it is missing."""
    for directory in (instance / "private", instance / "private" / "extensions", private_path(instance)):
        require_private_directory(directory, create=True)
    return private_path(instance)


def send_secret_path(instance: Path) -> Path:
    return private_path(instance) / "send.key"


def root_binding(instance: Path) -> Path:
    return private_path(instance) / "binding.json"


def setup_marker_path(instance: Path) -> Path:
    """Present while the app itself is finishing a setup it started (``setup.py``); never written by hand."""
    return private_path(instance) / "linking.json"


def unlinked_marker_path(instance: Path) -> Path:
    """Present once WhatsApp itself dropped this linked device, until the owner links a phone again. The helper can exit
    before its library deleted the session row, so the row alone would still read as linked."""
    return private_path(instance) / "unlinked"


def data_path(instance: Path) -> Path:
    return private_path(instance) / "data"


def outbox_path(instance: Path) -> Path:
    """Where a proposed file waits for the owner's approval: the helper opens it there by its SHA-256 alone."""
    return data_path(instance) / "outbox"


def bundled_helper() -> Path:
    """The helper built into this package for this platform; absent where no build ships."""
    return Path(__file__).parent / "bin" / NAME


def _usable(helper: Path) -> bool:
    return helper.is_file() and os.access(helper, os.X_OK)


def helper(instance: Path) -> Path | None:
    """The helper a new link uses: the one built into this package, else the newest copy an earlier link installed whose
    content still matches the folder it was installed under. None when this computer has neither."""
    if _usable(bundled_helper()):
        return bundled_helper()
    copies = [path for path in (instance / "runtime" / "connectors" / NAME).glob("*/" + NAME)
              if re.fullmatch(r"[0-9a-f]{40}", path.parent.name) and regular_path(path) and _usable(path)]
    for path in sorted(copies, key=lambda item: item.stat().st_mtime, reverse=True):
        if hashlib.sha256(path.read_bytes()).hexdigest()[:40] == path.parent.name:
            return path
    return None


PLATFORM = sys.platform


def socket_limit() -> int:
    """sockaddr_un.sun_path: 108 bytes on Linux, 104 on macOS (both include the final NUL)."""
    return 104 if PLATFORM == "darwin" else 108


def private_binding(binding: Path) -> bool:
    """Whether nobody but this user may read the binding file.

    Unix reads the mode from the plain stat, exactly as before. Windows keeps no mode on an ordinary file and reports
    0o666 for it, so the installed system layer's private files read the file's access rules instead."""
    if PLATFORM != "win32":
        return not binding.stat().st_mode & 0o077
    from qorqut_system import private_files
    return private_files.is_private(private_files.stat_entry(binding.parent, binding.name))


def socket_fits(path) -> bool:
    return len(os.fsencode(str(path))) < socket_limit()


def linked(instance: Path) -> bool:
    """The helper's session store holds a linked device WhatsApp has not dropped. Reads one row count; never reads keys or
    contacts WhatsApp."""
    if unlinked_marker_path(instance).is_file():
        return False
    store = data_path(instance) / "session.sqlite3"
    if not store.is_file() or store.is_symlink():
        return False
    try:
        connection = sqlite3.connect("file:" + quote(str(store)) + "?mode=rw", uri=True, timeout=5)
        try:
            return connection.execute("SELECT 1 FROM whatsmeow_device LIMIT 1").fetchone() is not None
        finally:
            connection.close()
    except sqlite3.OperationalError as problem:
        # A store its helper holds locked is in use, not unlinked: a busy moment must never read as "not set up", which
        # would stop a working receiver or let a cancel remove a working binding.
        return "locked" in str(problem) or "busy" in str(problem)
    except sqlite3.Error:
        return False


def pending_send(value: dict, instance: Path) -> dict | None:
    """The managed-send transport of a read-only binding the app is finishing (marker and secret present), before its
    version 2 binding can record the account reference. None otherwise."""
    if value["version"] != 1 or not setup_marker_path(instance).is_file() or not send_secret_path(instance).is_file():
        return None
    return {"socket": str(Path(value["socket"]).parent / "send.sock"), "secret_file": str(send_secret_path(instance))}


def regular_path(path: Path) -> bool:
    return path.is_absolute() and ".." not in path.parts and not any(
        p.is_symlink() for p in (path, *path.parents))


BINDING_V1 = {"version", "agent_id", "binary", "sha256", "socket"}
SEND_KEYS = {"socket", "secret_file", "account_ref"}


def validate_binding(value, instance: Path) -> dict:
    """Version 1 (read-only) or version 2 (read-only plus the managed-send transport) of the installation binding."""
    try:
        version = value["version"]
        if version == 1 and set(value) != BINDING_V1 or version == 2 and set(value) != BINDING_V1 | {"managed_send"}:
            raise ValueError()
        if version not in (1, 2) or str(UUID(value["agent_id"])) != value["agent_id"]:
            raise ValueError()
        binary = Path(value["binary"])
        base = instance / "runtime/connectors" / NAME
        if (not regular_path(binary) or binary.name != NAME or binary.parent.parent != base
                or re.fullmatch(r"[0-9a-f]{40}", binary.parent.name) is None
                or re.fullmatch(r"[0-9a-f]{64}", value["sha256"]) is None
                or value["socket"] not in {str(socket_path(instance)), str(Path("/run") / runtime_name(instance) / "read.sock")}):
            raise ValueError()
        if version == 2:
            send = value["managed_send"]
            if (set(send) != SEND_KEYS or send["socket"] not in {str(send_socket_path(instance)), str(Path("/run") / runtime_name(instance) / "send.sock")}
                    or send["secret_file"] != str(send_secret_path(instance))
                    or re.fullmatch(r"[0-9a-f]{64}", send["account_ref"]) is None):
                raise ValueError()
    except (ValueError, TypeError, KeyError):
        raise DomainError("invalid_configuration", "Invalid personal WhatsApp installation binding") from None
    return value


def load_binding(instance: Path) -> dict | None:
    """The validated installation binding, or None when the reader is not installed. Resolved from the runtime's
    instance root, never from the mutable ``current`` release pointer."""
    binding = root_binding(instance)
    if not regular_path(binding):
        raise DomainError("invalid_configuration", "Personal WhatsApp binding may not cross a symlink")
    if not binding.exists():
        return None
    try:
        if not private_binding(binding):
            raise ValueError()
        return validate_binding(json.loads(binding.read_text()), instance)
    except (OSError, ValueError, TypeError):
        raise DomainError("invalid_configuration", "Personal WhatsApp binding must be private, valid JSON") from None


def managed_send(instance: Path) -> dict | None:
    """The managed-send settings of a version 2 binding for its exact agent, else None (read-only installations)."""
    value = load_binding(instance)
    if value is None or value["version"] != 2:
        return None
    return {"agent_id": value["agent_id"], **value["managed_send"]}


def launch(paths, data) -> tuple[dict | None, dict | None]:
    if data["role"]["id"] != "ordubashy" or data["scope"]["kind"] != "ecosystem":
        return None, None
    value = load_binding(paths.instance_root)
    if value is None:
        return None, None
    if value["agent_id"] != data["agent_id"]:
        return None, None
    binary = Path(value["binary"])
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return {"prepared": False, "reason": "reader_not_installed"}, None
    if not linked(paths.instance_root):
        return {"prepared": False, "reason": "not_linked"}, None
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != value["sha256"]:
            raise DomainError("invalid_configuration", "Personal WhatsApp binary failed its installation integrity check")
    return {"prepared": True}, {"command": str(binary)}
