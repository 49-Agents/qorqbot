from __future__ import annotations

from datetime import datetime, timezone
import json

from qorqut.extension_private import PrivateFolder
from qorqut_operations.contracts import DomainError

from . import ID

CONNECTION, PRIVACY = "connection.json", "privacy.json"


def _invalid(message="A private iMessage file is not valid"):
    return DomainError("invalid_configuration", message)


def _read(root, name, keys) -> dict | None:
    data = PrivateFolder(root, ID).read(name)
    if data is None:
        return None
    try:
        value = json.loads(data)
    except ValueError:
        value = None
    if not isinstance(value, dict) or set(value) != keys:
        raise _invalid()
    return value


def load(root) -> dict | None:
    """``{agent_id, connected_at}``, or None while iMessage is off."""
    record = _read(root, CONNECTION, {"agent_id", "connected_at"})
    if record is not None and not all(isinstance(value, str) for value in record.values()):
        raise _invalid()
    return record


def save(root, agent_id) -> None:
    record = {"agent_id": agent_id, "connected_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    PrivateFolder(root, ID).write(CONNECTION, json.dumps(record).encode())


def forget(root) -> None:
    """Keeps the privacy choices, so turning on again never shows a hidden chat."""
    PrivateFolder(root, ID).remove(CONNECTION)


def rules(root) -> list:
    """An invalid file is refused, never read as no rules."""
    from qorqut_whatsapp.privacy import _validated
    value = _read(root, PRIVACY, {"version", "chats"})
    try:
        return [] if value is None else _validated(value)
    except DomainError:
        raise _invalid("The iMessage chat privacy rules file is invalid") from None


def save_rules(root, chats) -> None:
    PrivateFolder(root, ID).write(PRIVACY, json.dumps({"version": 1, "chats": chats}, indent=2).encode())
