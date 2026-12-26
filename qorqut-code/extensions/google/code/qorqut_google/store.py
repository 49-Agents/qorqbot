"""The Google keys of this installation, one for each connected account, kept in the extension's private folder.

``runtime.extension_private("google")`` is ``<instance>/private/extensions/google/`` (0700 folders, 0600 files, no symlinks;
see ``qorqut.extension_private``). These files live there:

* ``connection.json``: the first connected account, ``{email, client_id, client_secret, refresh_token, scopes, agent_id,
  connected_at}``. It is the only place the Google app id, the app secret and the lasting refresh key are kept; the email
  engine holds them in memory only and Qorqbot hands them over after every engine start.
* ``more-connections.json``: ``{"connections": [...]}``, the same record for every further account. An account stays in the file
  it was saved in, also when the first one is disconnected: the calendar connection ``google`` never comes to mean another one.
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
MORE = "more-connections.json"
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


def _same(record, address) -> bool:
    return account_id(record["email"]) == account_id(address)


def _valid_more(value) -> bool:
    return (isinstance(value, dict) and set(value) == {"connections"} and isinstance(value["connections"], list)
            and bool(value["connections"]) and all(_valid_connection(record) for record in value["connections"]))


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


# -- the connections -----------------------------------------------------------------------------------------------------

def load(folder) -> dict | None:
    """The first account's saved connection (``connection.json``), or None."""
    return _read(folder, CONNECTION, _valid_connection, "connection")


def _more(folder) -> list:
    saved = _read(folder, MORE, _valid_more, "connection")
    return saved["connections"] if saved is not None else []


def load_all(folder) -> list:
    """Every saved connection, the first account's first; empty when nothing is connected."""
    first = load(folder)
    return [*([first] if first is not None else []), *_more(folder)]


def save(folder, record) -> None:
    """Save the connection of one account, each file replaced atomically (the folder's temporary file, rename and sync). An
    account that is already saved gets its new key in its place."""
    if not _valid_connection(record):
        raise _invalid("connection")
    first, more = load(folder), _more(folder)
    if first is None and not more or first is not None and _same(first, record["email"]):
        _write(folder, CONNECTION, record, _valid_connection, "connection")
        return
    kept = [record if _same(item, record["email"]) else item for item in more]
    _write(folder, MORE, {"connections": kept if record in kept else [*kept, record]}, _valid_more, "connection")


def forget(folder, address=None) -> None:
    """Remove the saved connection of ``address``, or every one without it; none saved is not an error."""
    if address is None:
        folder.remove(CONNECTION)
        folder.remove(MORE)
        return
    first, more = load(folder), _more(folder)
    if first is not None and _same(first, address):
        folder.remove(CONNECTION)
    kept = [item for item in more if not _same(item, address)]
    if not kept:
        folder.remove(MORE)
    elif kept != more:
        _write(folder, MORE, {"connections": kept}, _valid_more, "connection")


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
