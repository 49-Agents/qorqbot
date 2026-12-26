"""Puts internal ids in the place of public ones in the arguments of a call, before anything validates, hashes or plans them. A
value that names nothing stays as it is."""

from __future__ import annotations

from collections.abc import Mapping
import re

from . import public_ids
from .references import rewritten

# The kind of an inbox event's public id. Its target is the integer id as text, and a schema says ``x-record`` with this kind
# where it takes one: calendars and CRM have event ids of their own.
INBOX_EVENT_KIND = "inbox_event"
EVENT_NUMBER = re.compile(r"[1-9][0-9]{0,17}")
# Ids within the items of these list arguments, where the item schema has the field. Elsewhere ``message_id`` and the like can
# be the ids of a mail or chat provider.
LIST_ITEM_IDS = {
    "note_refs": (("message_id",),),
    "dispositions": (("reply_id",),),
    "items": (("reply_id",), ("next_actor_id",), ("evidence", "id"), ("ref", "id"), ("rule", "id")),
}


def inbox_event_id(connection, value):
    """The integer id of the inbox event that the string ``value`` names, or ``value`` itself."""
    if public_ids.is_public(value):
        found = connection.execute("SELECT target FROM public_ids WHERE kind=? AND id=? COLLATE NOCASE",
                                   (INBOX_EVENT_KIND, value)).fetchone()
        if found is not None:
            return int(found[0])
    return int(value) if EVENT_NUMBER.fullmatch(value) else value


def translate(connection, schema, arguments, references=None):
    """``references`` is the operation's ``complete_references``: a ``Ref`` of a fixed kind marks an id of that kind."""
    if not isinstance(arguments, Mapping):
        return arguments
    arguments = _translated(connection, schema, arguments)
    for ref in getattr(references, "refs", ()):
        if ref.kind is not None:
            arguments = _at(connection, arguments, ref.path, ref.id_key, ref.kind)
    return arguments


def _internal(connection, value, kind=None):
    found = public_ids.resolve(connection, value)
    # Only the public id of a receipt names it; its target is a key.
    return value if found is None or found[0] == "receipt" or kind not in (None, found[0]) else found[1]


def _at(connection, value, path, key, kind=None):
    def change(holder):
        identity = holder.get(key)
        stored = _internal(connection, identity, kind) if isinstance(identity, str) else identity
        return holder if stored == identity else {**holder, key: stored}
    return rewritten(value, path, change)


def _translated(connection, schema, value, name=""):
    if isinstance(value, Mapping):
        properties = _properties(schema)
        if not properties:  # an opaque payload, such as the cells of a row: its text can look like an id
            return value
        # A reference that states its type names an existing record.
        reference = all(field in properties and isinstance(value.get(field), str) for field in ("type", "id"))
        return {key: _internal(connection, item) if reference and key == "id"
                else _translated(connection, properties.get(key), item, key) for key, item in value.items()}
    if isinstance(value, list):
        items = schema.get("items") if isinstance(schema, Mapping) else None
        value = [_translated(connection, items, item, name) for item in value]
        if name in LIST_ITEM_IDS:
            properties = _properties(items)
            for field in LIST_ITEM_IDS[name]:
                if field[0] in properties:
                    value = _at(connection, value, ("*", *field[:-1]), field[-1])
        return value
    if not isinstance(value, str):
        return value
    if isinstance(schema, Mapping) and schema.get("x-record") == INBOX_EVENT_KIND:
        return inbox_event_id(connection, value)
    # A bare ``id`` of plain text is where a caller chooses the id of a new record.
    named = name.endswith(("_id", "_ids")) or name in ("blocked_by", "related_task")
    if any(part.get("format") == "uuid" for part in _parts(schema)):
        return _internal(connection, value)
    if name == "document_id":
        # An older document can have an id of its own that looks like a public one; the read, which knows its scope, refuses it
        # when it also names another document.
        own = connection.execute("SELECT 1 FROM documents WHERE id=?", (value,)).fetchone()
        return value if own is not None else _internal(connection, value, "record")
    return _internal(connection, value) if named else value


def _parts(schema):
    """The schema with every branch of its ``oneOf``, ``anyOf`` and ``allOf``."""
    if isinstance(schema, Mapping):
        yield schema
        for keyword in ("oneOf", "anyOf", "allOf"):
            for branch in schema.get(keyword) or ():
                yield from _parts(branch)


def _properties(schema):
    return {name: item for part in _parts(schema) for name, item in (part.get("properties") or {}).items()}
