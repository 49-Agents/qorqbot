"""The one Google key of this installation, kept in the extension's private folder.

``runtime.extension_private("google")`` is ``<instance>/private/extensions/google/`` (0700 folders, 0600 files, no symlinks;
see ``qorqut.extension_private``). Three files live there:

* ``connection.json``: the connected account, ``{email, client_id, client_secret, refresh_token, scopes, agent_id,
  connected_at}``. It is the only place the Google app id, the app secret and the lasting refresh key are kept; the email
  engine holds them in memory only and Qorqbot hands them over after every engine start.
* ``pending.json``: a connect in progress (the same app id and secret, the PKCE verifier, the ``state``, the loopback port
  and the expiry), written by ``google_setup connect`` and removed when it ends.
* ``approval.json``: the owner's one approval of the set-up (``google_setup_start``), unused until a connection is saved.
* ``calendar-only.json``: exactly ``{"format": 1}``. It makes Google ready for an installation that only has an own-client Google
  Calendar entry in the owner's calendar file and no saved key; the carry-over of an older installation and the Calendar helper
  write it, and a connection or a disconnect removes it. It is never a key and carries no value.

Nothing here logs, and no error quotes a value: a file that is not valid raises a fixed ``invalid_configuration`` text, and
``public`` is the only shape that may leave the service.
"""

from __future__ import annotations

import hashlib
import json

from qorqut_operations.contracts import DomainError

CONNECTION, PENDING, APPROVAL, CALENDAR_ONLY = "connection.json", "pending.json", "approval.json", "calendar-only.json"
KEYS = ("email", "client_id", "client_secret", "refresh_token", "scopes", "agent_id", "connected_at")
SECRETS = ("client_secret", "refresh_token")
PENDING_KEYS = ("client_id", "client_secret", "verifier", "state", "port", "expires_at", "agent_id")
APPROVAL_KEYS = ("approved_at", "agent_id", "plan")
MARKER = {"format": 1}


def account_id(address) -> str:
    """The email engine's account id of a Gmail address: ``g`` and the first 16 hex characters of the SHA-256 of the
    lower-cased address."""
    return "g" + hashlib.sha256(str(address).strip().lower().encode()).hexdigest()[:16]


def _invalid(what):
    return DomainError("invalid_configuration", f"The saved Google {what} is not valid")


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_connection(record) -> bool:
    return (isinstance(record, dict) and set(record) == set(KEYS)
            and all(_text(record[key]) for key in KEYS if key != "scopes")
            and isinstance(record["scopes"], list) and bool(record["scopes"]) and all(_text(item) for item in record["scopes"]))


def _valid_pending(record) -> bool:
    return (isinstance(record, dict) and set(record) == set(PENDING_KEYS)
            and all(_text(record[key]) for key in ("client_id", "client_secret", "verifier", "state", "agent_id"))
            and type(record["port"]) is int and 0 < record["port"] < 65536
            and isinstance(record["expires_at"], (int, float)) and not isinstance(record["expires_at"], bool))


def _valid_approval(record) -> bool:
    return isinstance(record, dict) and set(record) == set(APPROVAL_KEYS) and all(_text(record[key]) for key in APPROVAL_KEYS)


def _read(folder, name, valid, what):
    """The parsed file, or None when absent; DomainError ``invalid_configuration`` for a file that is not private or not valid."""
    data = folder.read(name)
    if data is None:
        return None
    try:
        record = json.loads(data)
    except ValueError:
        raise _invalid(what) from None
    if not valid(record):
        raise _invalid(what)
    return record


def _write(folder, name, record, valid, what):
    if not valid(record):
        raise _invalid(what)
    folder.write(name, json.dumps(record, sort_keys=True).encode())


# -- the connection ------------------------------------------------------------------------------------------------------

def load(folder) -> dict | None:
    """The saved connection, or None when nothing is connected."""
    return _read(folder, CONNECTION, _valid_connection, "connection")


def save(folder, record) -> None:
    """Replace the connection atomically (the folder's temporary file, rename and sync)."""
    _write(folder, CONNECTION, record, _valid_connection, "connection")


def forget(folder) -> None:
    """Remove the saved connection; none saved is not an error."""
    folder.remove(CONNECTION)


def public(record) -> dict:
    """The connection without the app secret and the refresh key: ``{email, scopes, agent_id, connected_at, account_id}``."""
    shown = {key: record[key] for key in KEYS if key not in SECRETS and key != "client_id"}
    shown["account_id"] = account_id(record["email"])
    return shown


# -- a connect in progress -------------------------------------------------------------------------------------------------

def load_pending(folder) -> dict | None:
    return _read(folder, PENDING, _valid_pending, "set-up record")


def save_pending(folder, record) -> None:
    _write(folder, PENDING, record, _valid_pending, "set-up record")


def clear_pending(folder) -> None:
    folder.remove(PENDING)


# -- the owner's approval ----------------------------------------------------------------------------------------------------

def load_approval(folder) -> dict | None:
    return _read(folder, APPROVAL, _valid_approval, "approval record")


def save_approval(folder, record) -> None:
    _write(folder, APPROVAL, record, _valid_approval, "approval record")


def clear_approval(folder) -> None:
    folder.remove(APPROVAL)


# -- Calendar alone ------------------------------------------------------------------------------------------------------------

def _valid_marker(record) -> bool:
    return isinstance(record, dict) and set(record) == {"format"} and type(record["format"]) is int and record["format"] == 1


def load_calendar_only(folder) -> bool:
    """Whether the marker is there and valid; a marker that is not exactly ``{"format": 1}`` raises ``invalid_configuration``."""
    return _read(folder, CALENDAR_ONLY, _valid_marker, "Calendar record") is not None


def save_calendar_only(folder) -> None:
    _write(folder, CALENDAR_ONLY, dict(MARKER), _valid_marker, "Calendar record")


def clear_calendar_only(folder) -> None:
    folder.remove(CALENDAR_ONLY)
