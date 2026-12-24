"""The one connected Fastmail account, kept in Fastmail's private folder (``<instance>/private/extensions/fastmail/``, files 0600,
folders 0700).

Two files hold it. ``setup.json`` is the key set-up's saved value, the API token exactly as the owner typed it or Ordubashy
handed it in (``api_token``); ``qorqut.extension_setup.KeySetup`` writes and removes it. ``connection.json`` holds the rest, none
of it secret: the address and the JMAP account id Fastmail named when the token was checked. ``load`` joins them into the one
record the tools and the mail hand-over read; it is None unless both files are there.

Both files are only ever read through the private-file helpers: a file or folder with the wrong mode or owner, or a symlink, is
refused and never read. Nothing here logs the token or puts it in an error; ``public`` is the only shape that may leave the
service."""

from __future__ import annotations

import hashlib
import json

from qorqut_operations.contracts import DomainError

from qorqut.extension_setup import SETUP_FILE

ID = "fastmail"
CONNECTION_FILE = "connection.json"
IDENTITY = ("address", "jmap_account_id")
SECRETS = ("api_token",)
KEYS = (*IDENTITY, *SECRETS)


def _invalid():
    return DomainError("invalid_configuration", "The Fastmail connection record is not valid")


def registry_id(jmap_account_id) -> str:
    """The email engine's id of the connected account: ``f`` and the first 16 hex characters of SHA-256 of the JMAP account id.
    The engine's account routes, receipts and ledger all speak this id."""
    return "f" + hashlib.sha256(str(jmap_account_id).encode()).hexdigest()[:16]


def _read(folder, name, keys) -> dict | None:
    """The file ``name`` as an object with exactly ``keys``, each a non-empty string; None when there is no such file."""
    data = folder.read(name)
    if data is None:
        return None
    try:
        record = json.loads(data)
    except ValueError:
        raise _invalid() from None
    if (not isinstance(record, dict) or set(record) != set(keys)
            or not all(isinstance(record[key], str) and record[key] for key in keys)):
        raise _invalid()
    return record


def load(folder) -> dict | None:
    """The saved record ``{address, jmap_account_id, api_token}`` (all strings), or None when nothing is connected or only
    one of the two files is there. A file or folder that is not private (mode, owner, symlink) or not a valid record raises
    DomainError ``invalid_configuration`` and its contents are never read."""
    identity = _read(folder, CONNECTION_FILE, IDENTITY)
    if identity is None:
        return None
    tokens = _read(folder, SETUP_FILE, SECRETS)
    return None if tokens is None else {**identity, **tokens}


def present(folder) -> tuple[bool, bool]:
    """Whether ``(setup.json, connection.json)`` exist. Nothing is read."""
    return folder.exists(SETUP_FILE), folder.exists(CONNECTION_FILE)


def save_identity(folder, record) -> None:
    """Replace ``connection.json`` with the two non-secret keys of ``record`` (extra keys are not written)."""
    if not isinstance(record, dict) or not all(isinstance(record.get(key), str) and record[key] for key in IDENTITY):
        raise _invalid()
    folder.write(CONNECTION_FILE, json.dumps({key: record[key] for key in IDENTITY}, sort_keys=True).encode())


def delete(folder) -> None:
    """Remove both files; a missing one is not an error."""
    folder.remove(CONNECTION_FILE)
    folder.remove(SETUP_FILE)


def public(record) -> dict:
    """The record without the token, plus the engine's id of the account: ``{address, jmap_account_id, account_id}``."""
    return {**{key: record[key] for key in IDENTITY}, "account_id": registry_id(record["jmap_account_id"])}
