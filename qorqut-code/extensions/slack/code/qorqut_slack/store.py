from __future__ import annotations

import json

from qorqut_operations.contracts import DomainError

from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import SETUP_FILE

# setup.json (the two tokens, written by KeySetup) and connection.json (no secrets) make up one record.
ID = "slack"
CONNECTION_FILE = "connection.json"
IDENTITY = ("team_id", "team_name", "user_id", "user_name", "agent_id", "connected_at")
SECRETS = ("app_token", "user_token")
KEYS = (*IDENTITY, *SECRETS)


def _invalid() -> DomainError:
    return DomainError("invalid_configuration", "The Slack connection record is not valid")


def _checked(record, keys, exact=False) -> dict:
    if (not isinstance(record, dict) or not all(isinstance(record.get(key), str) for key in keys)
            or exact and len(record) != len(keys)):
        raise _invalid()
    return {key: record[key] for key in keys}


def folder(root) -> PrivateFolder:
    return PrivateFolder(root, ID)


def _read(where, name, keys) -> dict | None:
    data = where.read(name)
    if data is None:
        return None
    try:
        record = json.loads(data)
    except ValueError:
        record = None
    return _checked(record, keys, exact=True)


def _write(where, name, record):
    where.write(name, json.dumps(record, sort_keys=True).encode())


def load(root) -> dict | None:
    """All ``KEYS`` as strings, or None unless both files exist; DomainError for an unsafe or invalid file."""
    where = folder(root)
    identity = _read(where, CONNECTION_FILE, IDENTITY)
    tokens = None if identity is None else _read(where, SETUP_FILE, SECRETS)
    return None if tokens is None else {**identity, **tokens}


def present(root) -> tuple[bool, bool]:
    """Whether (setup.json, connection.json) exist."""
    where = folder(root)
    return where.exists(SETUP_FILE), where.exists(CONNECTION_FILE)


def save_identity(root, record) -> None:
    _write(folder(root), CONNECTION_FILE, _checked(record, IDENTITY))


def save(root, record) -> None:
    # Tokens first, so a new identity is never joined to old tokens.
    tokens, identity = _checked(record, SECRETS), _checked(record, IDENTITY)
    where = folder(root)
    _write(where, SETUP_FILE, tokens)
    _write(where, CONNECTION_FILE, identity)


def delete(root) -> None:
    where = folder(root)
    where.remove(CONNECTION_FILE)
    where.remove(SETUP_FILE)


def public(record) -> dict:
    return {key: record[key] for key in IDENTITY}
