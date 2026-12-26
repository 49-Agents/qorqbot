"""setup.json (the token, written by KeySetup) and connection.json (no secrets) in Fastmail's private folder."""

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


def _filled(record, keys):
    return isinstance(record, dict) and all(isinstance(record.get(key), str) and record[key] for key in keys)


def registry_id(jmap_account_id):
    return "f" + hashlib.sha256(str(jmap_account_id).encode()).hexdigest()[:16]


def _read(folder, name, keys):
    if (data := folder.read(name)) is None:
        return None
    try:
        record = json.loads(data)
    except ValueError:
        raise _invalid() from None
    if not _filled(record, keys) or set(record) != set(keys):
        raise _invalid()
    return record


def load(folder):
    """{address, jmap_account_id, api_token}, or None unless both files exist."""
    if (identity := _read(folder, CONNECTION_FILE, IDENTITY)) is None:
        return None
    tokens = _read(folder, SETUP_FILE, SECRETS)
    return None if tokens is None else {**identity, **tokens}


def present(folder):
    """(setup.json exists, connection.json exists)"""
    return folder.exists(SETUP_FILE), folder.exists(CONNECTION_FILE)


def save_identity(folder, record):
    if not _filled(record, IDENTITY):
        raise _invalid()
    folder.write(CONNECTION_FILE, json.dumps({key: record[key] for key in IDENTITY}, sort_keys=True).encode())


def delete(folder):
    folder.remove(CONNECTION_FILE)
    folder.remove(SETUP_FILE)


def public(record):
    return {**{key: record[key] for key in IDENTITY}, "account_id": registry_id(record["jmap_account_id"])}
