import hashlib
import json

from qorqut_operations.contracts import DomainError

CONNECTION, PENDING, APPROVAL, CALENDAR_ONLY = "connection.json", "pending.json", "approval.json", "calendar-only.json"
MORE = "more-connections.json"


def account_id(address) -> str:
    return "g" + hashlib.sha256(str(address).strip().lower().encode()).hexdigest()[:16]


def _texts(*values):
    return all(isinstance(value, str) and value.strip() for value in values)


def _has(record, names):
    return isinstance(record, dict) and set(record) == set(names.split())


def _connection(record):
    return (_has(record, "email client_id client_secret refresh_token scopes agent_id connected_at")
            and _texts(*(value for key, value in record.items() if key != "scopes"))
            and isinstance(record["scopes"], list) and record["scopes"] and _texts(*record["scopes"]))


def _more_connections(value):
    return (_has(value, "connections") and isinstance(value["connections"], list) and value["connections"]
            and all(map(_connection, value["connections"])))


def _pending(record):
    return (_has(record, "client_id client_secret verifier state port expires_at agent_id")
            and _texts(*(record[key] for key in ("client_id", "client_secret", "verifier", "state", "agent_id")))
            and type(record["port"]) is int and 0 < record["port"] < 65536
            and isinstance(record["expires_at"], (int, float)) and not isinstance(record["expires_at"], bool))


def _approval(record):
    return _has(record, "approved_at agent_id plan") and _texts(*record.values())


def _marker(record):
    return _has(record, "format") and type(record["format"]) is int and record["format"] == 1


_FILES = {CONNECTION: (_connection, "connection"), MORE: (_more_connections, "connection"),
          PENDING: (_pending, "set-up record"), APPROVAL: (_approval, "approval record"),
          CALENDAR_ONLY: (_marker, "Calendar record")}


def _checked(name, record):
    valid, what = _FILES[name]
    if not valid(record):
        raise DomainError("invalid_configuration", f"The saved Google {what} is not valid")
    return record


def _read(folder, name):
    data = folder.read(name)
    if data is None:
        return None
    try:
        record = json.loads(data)
    except ValueError:
        raise DomainError("invalid_configuration", f"The saved Google {_FILES[name][1]} is not valid") from None
    return _checked(name, record)


def _write(folder, name, record):
    folder.write(name, json.dumps(_checked(name, record), sort_keys=True).encode())


def load(folder) -> dict | None:
    return _read(folder, CONNECTION)


def _more(folder):
    saved = _read(folder, MORE)
    return [] if saved is None else saved["connections"]


def load_all(folder) -> list:
    first = load(folder)
    return [*([] if first is None else [first]), *_more(folder)]


def _same(record, address):
    return account_id(record["email"]) == account_id(address)


def save(folder, record) -> None:
    _checked(CONNECTION, record)
    first, more = load(folder), _more(folder)
    # An account stays in the file it was first saved in.
    if (not more) if first is None else _same(first, record["email"]):
        return _write(folder, CONNECTION, record)
    kept = [record if _same(item, record["email"]) else item for item in more]
    _write(folder, MORE, {"connections": kept if record in kept else [*kept, record]})


def forget(folder, address=None) -> None:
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
        _write(folder, MORE, {"connections": kept})


def public(record) -> dict:
    shown = {key: record[key] for key in ("email", "scopes", "agent_id", "connected_at")}
    return {**shown, "account_id": account_id(record["email"])}


def load_pending(folder) -> dict | None:
    return _read(folder, PENDING)


def save_pending(folder, record) -> None:
    _write(folder, PENDING, record)


def clear_pending(folder) -> None:
    folder.remove(PENDING)


def load_approval(folder) -> dict | None:
    return _read(folder, APPROVAL)


def save_approval(folder, record) -> None:
    _write(folder, APPROVAL, record)


def clear_approval(folder) -> None:
    folder.remove(APPROVAL)


def load_calendar_only(folder) -> bool:
    return _read(folder, CALENDAR_ONLY) is not None


def save_calendar_only(folder) -> None:
    _write(folder, CALENDAR_ONLY, {"format": 1})


def clear_calendar_only(folder) -> None:
    folder.remove(CALENDAR_ONLY)
