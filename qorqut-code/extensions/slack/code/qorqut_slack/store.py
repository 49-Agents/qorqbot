"""The one connected Slack workspace, kept in Slack's private folder (``<instance>/private/extensions/slack/``, files 0600,
folders 0700).

Two files hold it. ``setup.json`` is the key set-up's saved values, the two tokens exactly as the owner typed them or
Ordubashy handed them in (``app_token``, ``user_token``); ``qorqut.extension_setup.KeySetup`` writes and removes it.
``connection.json`` holds the rest, none of it secret: the workspace and the person Slack named when the keys were checked,
the Ordubashy the connection was made for, and when. ``load`` joins them into the one record the tools, the listener and the
send program read; it is None unless both files are there.

Both files are only ever read through the private-file helpers: a file or folder with the wrong mode or owner, or a symlink,
is refused and never read. Nothing here logs a token or puts one in an error; ``public`` is the only shape that may leave the
service."""

from __future__ import annotations

import json

from qorqut_operations.contracts import DomainError

from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import SETUP_FILE

ID = "slack"
CONNECTION_FILE = "connection.json"
IDENTITY = ("team_id", "team_name", "user_id", "user_name", "agent_id", "connected_at")
SECRETS = ("app_token", "user_token")
KEYS = (*IDENTITY, *SECRETS)


def _invalid():
    return DomainError("invalid_configuration", "The Slack connection record is not valid")


def folder(root) -> PrivateFolder:
    """Slack's private folder of the instance at ``root``. Making the object creates and reads nothing."""
    return PrivateFolder(root, ID)


def _read(where, name, keys) -> dict | None:
    """The file ``name`` as an object with exactly ``keys``, each a string; None when there is no such file."""
    data = where.read(name)
    if data is None:
        return None
    try:
        record = json.loads(data)
    except ValueError:
        raise _invalid() from None
    if not isinstance(record, dict) or set(record) != set(keys) or not all(isinstance(record[key], str) for key in keys):
        raise _invalid()
    return record


def load(root) -> dict | None:
    """The saved record ``{team_id, team_name, user_id, user_name, agent_id, connected_at, app_token, user_token}`` (all
    strings; ``connected_at`` ISO UTC), or None when nothing is connected or only one of the two files is there. A file or
    folder that is not private (mode, owner, symlink) or not a valid record raises DomainError ``invalid_configuration`` and
    its contents are never read."""
    where = folder(root)
    identity = _read(where, CONNECTION_FILE, IDENTITY)
    if identity is None:
        return None
    tokens = _read(where, SETUP_FILE, SECRETS)
    return None if tokens is None else {**identity, **tokens}


def present(root) -> tuple[bool, bool]:
    """Whether ``(setup.json, connection.json)`` exist. Nothing is read."""
    where = folder(root)
    return where.exists(SETUP_FILE), where.exists(CONNECTION_FILE)


def _checked(record, keys):
    if not isinstance(record, dict) or not all(isinstance(record.get(key), str) for key in keys):
        raise _invalid()
    return {key: record[key] for key in keys}


def save_identity(root, record) -> None:
    """Replace ``connection.json`` with the six non-secret keys of ``record`` (extra keys are not written)."""
    folder(root).write(CONNECTION_FILE, json.dumps(_checked(record, IDENTITY), sort_keys=True).encode())


def save(root, record) -> None:
    """Write both files from a whole record: the tokens first, then the identity, so a record is never joined from the
    new identity and the old tokens. Refuses an incomplete record."""
    tokens, identity = _checked(record, SECRETS), _checked(record, IDENTITY)
    where = folder(root)
    where.write(SETUP_FILE, json.dumps(tokens, sort_keys=True).encode())
    where.write(CONNECTION_FILE, json.dumps(identity, sort_keys=True).encode())


def delete(root) -> None:
    """Remove both files; a missing one is not an error."""
    where = folder(root)
    where.remove(CONNECTION_FILE)
    where.remove(SETUP_FILE)


def public(record) -> dict:
    """The record without either token: ``{team_id, team_name, user_id, user_name, agent_id, connected_at}``."""
    return {key: record[key] for key in IDENTITY}
