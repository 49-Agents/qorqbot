"""The names that people and agents see and type. One pool serves the records of every kind, letter case does not count, and an
id is never given twice, not even once its record is gone."""

from __future__ import annotations

import re
import secrets
import sqlite3

from qorqut_operations.contracts import DomainError, utc_now

INTERNAL_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
LENGTH = 6
ATTEMPTS = 20
# Separate statements, so that each one searches an index. A moved Task's id stays reserved: old references still hold it.
TAKEN = ("SELECT 1 FROM public_ids WHERE id = ? COLLATE NOCASE",
         "SELECT 1 FROM tasks WHERE id = ? COLLATE NOCASE",
         "SELECT 1 FROM task_moves WHERE task_id = ? COLLATE NOCASE")


def generate() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))


def is_public(value) -> bool:
    return isinstance(value, str) and len(value) == LENGTH and set(ALPHABET).issuperset(value.casefold())


def is_internal(value) -> bool:
    return isinstance(value, str) and INTERNAL_UUID.fullmatch(value) is not None


def taken(connection, identity) -> bool:
    return connection.execute(" UNION ALL ".join(TAKEN) + " LIMIT 1", (identity,) * len(TAKEN)).fetchone() is not None


def _draws(connection):
    for _ in range(ATTEMPTS):
        identity = generate()
        if not taken(connection, identity):
            yield identity
    raise DomainError("operation_unavailable", "No free public id was found; try again", retryable=True)


def allocate(connection) -> str:
    return next(_draws(connection))


def register(connection, kind, target, identity) -> None:
    connection.execute("INSERT INTO public_ids(id,kind,target,created_at) VALUES(?,?,?,?)", (identity, kind, target, utc_now()))


def name_of(connection, kind, target):
    found = connection.execute("SELECT id FROM public_ids WHERE kind=? AND target=?", (kind, target)).fetchone()
    return found and found[0]


def registered(connection, value, kind_hint=None):
    """The public id that the record ``value`` already has, by preference as a ``kind_hint``, or None. Writes nothing."""
    if not isinstance(value, str) or not value:
        return None
    if kind_hint is not None and (name := name_of(connection, kind_hint, value)) is not None:
        return name
    # A receipt can have the id of a Signoff as its target, but its name is not that of the Signoff.
    found = connection.execute("SELECT id FROM public_ids WHERE target=? AND kind<>'receipt' ORDER BY created_at, id LIMIT 1",
                               (value,)).fetchone()
    return found and found[0]


def public_id(connection, kind, target) -> str:
    """The public id of the record, drawn and registered when it has none under this kind."""
    if (name := name_of(connection, kind, target)) is not None:
        return name
    for identity in _draws(connection):
        try:
            register(connection, kind, target, identity)
        except sqlite3.IntegrityError:  # another writer took it after the check
            continue
        return identity


def public_for(connection, value, kind_hint=None):
    """What to show in place of the internal id ``value``, or None to show it as it is. The first showing of a UUID, or of a
    ``timeline`` entry, registers a name."""
    name = registered(connection, value, kind_hint)
    if name is None and (is_internal(value) or kind_hint == "timeline"):
        name = public_id(connection, kind_hint or "record", value)
    return name


def resolve(connection, value):
    """``(kind, internal id)`` of the record that ``value`` names, or None. A public id goes before the id of a Task, and that
    before any other internal id."""
    if isinstance(value, str) and value:
        for statement in ("SELECT kind,target FROM public_ids WHERE id = ? COLLATE NOCASE",
                          "SELECT 'task',id FROM tasks WHERE id = ? COLLATE NOCASE",
                          "SELECT kind,target FROM public_ids WHERE target = ? AND kind<>'receipt'"):
            if (found := connection.execute(statement, (value,)).fetchone()) is not None:
                return tuple(found)
    return None
