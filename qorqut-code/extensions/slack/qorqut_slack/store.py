"""The one connected Slack workspace, kept in ``<instance>/private/slack/connection.json`` (file 0600, folder 0700).

The record holds the app-level token and the user token, so it is only ever read through ``qorqut.private_files``: a file
or folder with the wrong mode or owner, or a symlink, is refused and never read. Nothing here logs a token or puts one in an
error; ``public`` is the only shape that may leave the service."""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets

from qorqut_operations.contracts import DomainError

from qorqut.private_files import fsync_directory, read_private_file, require_private_directory, write_private_file

FILE = "connection.json"
KEYS = ("team_id", "team_name", "user_id", "user_name", "agent_id", "app_token", "user_token", "connected_at")
SECRETS = ("app_token", "user_token")


def directory(root) -> Path:
    return Path(root) / "private" / "slack"


def _invalid():
    return DomainError("invalid_configuration", "The Slack connection record is not valid")


def load(root) -> dict | None:
    """The saved record ``{team_id, team_name, user_id, user_name, agent_id, app_token, user_token, connected_at}`` (all
    strings; ``connected_at`` ISO UTC), or None when nothing is connected. A file or folder that is not private (mode,
    owner, symlink) or not a valid record raises DomainError ``invalid_configuration`` and its contents are never read."""
    path = directory(root) / FILE
    if not os.path.lexists(path):
        return None
    try:
        record = json.loads(read_private_file(path))
    except ValueError:
        raise _invalid() from None
    if not isinstance(record, dict) or set(record) != set(KEYS) or not all(isinstance(record[key], str) for key in KEYS):
        raise _invalid()
    return record


def save(root, record) -> None:
    """Replace the record atomically (exclusive 0600 temporary file, rename, fsync). Creates the private folders."""
    if not isinstance(record, dict) or set(record) != set(KEYS) or not all(isinstance(record[key], str) for key in KEYS):
        raise _invalid()
    require_private_directory(Path(root) / "private", create=True)
    target = require_private_directory(directory(root), create=True)
    temporary = "." + FILE + "." + secrets.token_hex(6)
    write_private_file(target, temporary, json.dumps(record, sort_keys=True).encode())
    os.replace(target / temporary, target / FILE)
    fsync_directory(target)


def delete(root) -> None:
    """Remove the record; a missing one is not an error."""
    target = directory(root)
    if not os.path.lexists(target / FILE):
        return
    require_private_directory(target)
    os.unlink(target / FILE)
    fsync_directory(target)


def public(record) -> dict:
    """The record without either token: ``{team_id, team_name, user_id, user_name, agent_id, connected_at}``."""
    return {key: record[key] for key in KEYS if key not in SECRETS}
