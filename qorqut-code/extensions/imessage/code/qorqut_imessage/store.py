"""What iMessage keeps in its private folder (``private/extensions/imessage/``): ``connection.json``, which Ordubashy it was
turned on for and when, and ``privacy.json``, the chats the owner made private. No message is ever kept."""

from __future__ import annotations

from datetime import datetime, timezone
import json

from qorqut.extension_private import PrivateFolder
from qorqut_operations.contracts import DomainError

from . import ID

CONNECTION, PRIVACY = "connection.json", "privacy.json"


def _read(root, name, keys) -> dict | None:
    data = PrivateFolder(root, ID).read(name)
    if data is None:
        return None
    try:
        value = json.loads(data)
    except ValueError:
        value = None
    if not isinstance(value, dict) or set(value) != keys:
        raise DomainError("invalid_configuration", "A private iMessage file is not valid")
    return value


def load(root) -> dict | None:
    """``{agent_id, connected_at}``, or None while iMessage is not turned on."""
    record = _read(root, CONNECTION, {"agent_id", "connected_at"})
    if record is not None and not all(isinstance(value, str) for value in record.values()):
        raise DomainError("invalid_configuration", "A private iMessage file is not valid")
    return record


def save(root, agent_id) -> None:
    record = {"agent_id": agent_id, "connected_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    PrivateFolder(root, ID).write(CONNECTION, json.dumps(record).encode())


def forget(root) -> None:
    """Turn iMessage off. The owner's privacy choices stay, so turning it on again never shows a hidden chat."""
    PrivateFolder(root, ID).remove(CONNECTION)


def rules(root) -> list:
    """The owner's privacy rules, in WhatsApp's shape; a file that is not valid is refused, never read as no rules."""
    from qorqut_whatsapp.privacy import _validated
    value = _read(root, PRIVACY, {"version", "chats"})
    try:
        return [] if value is None else _validated(value)
    except DomainError:
        raise DomainError("invalid_configuration", "The iMessage chat privacy rules file is invalid") from None


def save_rules(root, chats) -> None:
    PrivateFolder(root, ID).write(PRIVACY, json.dumps({"version": 1, "chats": chats}, indent=2).encode())
