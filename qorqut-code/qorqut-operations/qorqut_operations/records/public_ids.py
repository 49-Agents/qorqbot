"""The public name of a record: six characters that name one record of any kind, for good.

Everything an agent or the owner reads can show a public id in place of the internal one, and every input can accept it
back. One pool serves every kind: ``ALPHABET`` is the Task alphabet (lowercase letters and digits without the look-alikes
0/o and 1/l/i, so an id can be read aloud, typed from a screenshot and quoted in chat), a new id is ``LENGTH`` characters
drawn at random, and an id is never reused, even after its record is gone. A registered id names one record, and its row
is never edited or deleted, so a note that quotes one either names the same record or nothing.

The registry table (``public_ids``) is declared by the host's composition (``qorqut.composition.public_ids``); this module
only reads and writes it, so the engine never imports the host. ``public_id`` keeps a record's row and draws one the first
time it is asked; ``resolve`` answers which record a public id names; ``public_for`` gives the public name an output should
show and is the one place a first showing costs a write (``is_internal`` and ``registered`` tell the shapes apart without
writing). A Task created since this pool exists is the one record whose key is its own public id (``TASK_ID_LENGTH``), so
its creation registers that id instead of drawing a second name; every other record, older Tasks included, is named by a
draw -- by the startup fill (``qorqut.storage.public_ids``) or by the first read that shows it
(``qorqut.composition.public_ids.names``).

Ids compare without regard to case, as Task ids always have. "Taken" means a registry row, any Task id in any scope --
archived and moved Tasks included -- and any id a Task move recorded: history left behind in the scopes a moved Task came
from keeps naming it, so those ids stay reserved."""

from __future__ import annotations

import re
import secrets
import sqlite3

from qorqut_operations.contracts import DomainError, utc_now

# The internal id of every UUID-keyed record, as ``contracts.new_id`` writes it.
INTERNAL_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
LENGTH = 6
# Draws before giving up. With a nearly empty id space a repeat is already rare; twenty in a row means something other
# than chance (a broken random source or a full space), which a caller should see rather than wait on.
ATTEMPTS = 20


def generate() -> str:
    """One random candidate id; ``allocate`` is the allocator that checks it."""
    return "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))


def is_public(value) -> bool:
    """Whether ``value`` is a public id this build issues: ``LENGTH`` characters of the alphabet, in either case (ids
    compare without case). Five characters are not one: the table accepts them only for a store that named a record
    before this pool existed, and no new one is drawn or registered that way."""
    return isinstance(value, str) and len(value) == LENGTH and set(value.casefold()) <= set(ALPHABET)


def is_internal(value) -> bool:
    """Whether ``value`` is the internal id of a UUID-keyed record: the whole string is one 36-character UUID."""
    return isinstance(value, str) and INTERNAL_UUID.fullmatch(value) is not None


# One lookup per place an id may already be taken, each comparing without case as Task ids always have. They are kept
# apart so a store can be asked for their query plans (``test_public_ids``), and every one of them searches an index: the
# registry's own id, the Task ids (``tasks_id_nocase``) and the ids of recorded moves (``task_moves_task_id_nocase``).
TAKEN = ("SELECT 1 FROM public_ids WHERE id = ? COLLATE NOCASE",
         "SELECT 1 FROM tasks WHERE id = ? COLLATE NOCASE",
         "SELECT 1 FROM task_moves WHERE task_id = ? COLLATE NOCASE")


def taken(connection, identity) -> bool:
    """Whether ``identity`` already names something: a registry row, a Task in any scope (Global, every project, archived
    included) or an id a relocation recorded. A moved Task's id stays reserved even after that Task is gone: history left
    in the scopes it moved out of (relationships, discussion references) names it there, and a new record with the id
    would inherit it."""
    return connection.execute(" UNION ALL ".join(TAKEN) + " LIMIT 1",
                              (identity, identity, identity)).fetchone() is not None


def allocate(connection) -> str:
    """A new public id that no record has, drawn with ``generate``; a taken draw is drawn again."""
    for _ in range(ATTEMPTS):
        identity = generate()
        if not taken(connection, identity):
            return identity
    raise DomainError("operation_unavailable", "No free public id was found; try again", retryable=True)


def register(connection, kind, target, identity) -> None:
    """Record that ``target`` is named ``identity``: a new Task's key is its own public id, so its creation writes the row
    it already has instead of drawing a second name. The row is never edited or deleted."""
    connection.execute("INSERT INTO public_ids(id,kind,target,created_at) VALUES(?,?,?,?)",
                       (identity, kind, target, utc_now()))


def registered(connection, value, kind_hint=None):
    """The public id already recorded for the record ``value`` names, or ``None``. Reads only: nothing is drawn or written,
    so a read unit can ask (a first showing is ``public_for``'s one short write instead). With ``kind_hint`` the name of
    that kind is preferred, and another kind's name for the same record is still found."""
    if not isinstance(value, str) or not value:
        return None
    if kind_hint is not None:
        row = connection.execute("SELECT id FROM public_ids WHERE kind=? AND target=?", (kind_hint, value)).fetchone()
        if row is not None:
            return row[0]
    # A ``receipt`` ID names a receipt, not the record that shares its target (an applied Signoff's).
    row = connection.execute("SELECT id FROM public_ids WHERE target=? AND kind<>'receipt' ORDER BY created_at, id LIMIT 1",
                             (value,)).fetchone()
    return None if row is None else row[0]


def public_id(connection, kind, target) -> str:
    """The public id of one record under ``kind``: its registered id, or a newly drawn and registered one. Asking twice
    for the same (kind, target) gives the same id, and one allocation is one row."""
    row = connection.execute("SELECT id FROM public_ids WHERE kind=? AND target=?", (kind, target)).fetchone()
    if row is not None:
        return row[0]
    for _ in range(ATTEMPTS):
        identity = generate()
        if taken(connection, identity):
            continue
        try:
            register(connection, kind, target, identity)
        except sqlite3.IntegrityError:
            # A concurrent writer registered the id between the check and this insert: draw again.
            continue
        return identity
    raise DomainError("operation_unavailable", "No free public id was found; try again", retryable=True)


def public_for(connection, value, kind_hint=None):
    """The public id naming the record whose internal id is ``value``, or ``None`` when nothing can name it.

    What the outputs show instead of an internal id: a registered record keeps the id it already has. A UUID first shown
    here gets one drawn and registered in this unit, under ``kind_hint`` when the caller states the family and ``record``
    otherwise; that is the one short write a first showing costs. Any other shape is named only under a kind whose ids are
    not UUIDs and that says so (``timeline``: an entry is eight hexadecimal characters), and never otherwise."""
    name = registered(connection, value, kind_hint)
    if name is not None:
        return name
    if is_internal(value) or kind_hint == "timeline":
        return public_id(connection, kind_hint or "record", value)
    return None


def resolve(connection, value):
    """The record ``value`` names, as ``(kind, target)``, or ``None``: exactly its public id first, then the exact id of an
    existing Task (stored Task ids are mixed: five characters, UUIDs, slugs and imported caller ids), then a full internal
    id registered under any kind. The exact public id always wins: a six-character public id made only of 2-9 and a-f can
    also look like the start of an internal id."""
    if not isinstance(value, str) or not value:
        return None
    row = connection.execute("SELECT kind,target FROM public_ids WHERE id = ? COLLATE NOCASE", (value,)).fetchone()
    if row is not None:
        return row[0], row[1]
    row = connection.execute("SELECT id FROM tasks WHERE id = ? COLLATE NOCASE", (value,)).fetchone()
    if row is not None:
        return "task", row[0]
    row = connection.execute("SELECT kind,target FROM public_ids WHERE target = ? AND kind<>'receipt'", (value,)).fetchone()
    return None if row is None else (row[0], row[1])


__all__ = ["ALPHABET", "ATTEMPTS", "INTERNAL_UUID", "LENGTH", "TAKEN", "allocate", "generate", "is_internal", "is_public",
           "public_for", "public_id", "register", "registered", "resolve", "taken"]
