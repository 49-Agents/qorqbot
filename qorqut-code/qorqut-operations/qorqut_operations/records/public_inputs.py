"""Reading a record's public name where an operation's argument names that record by an id.

An agent types what it read, and after this build that is usually the record's six characters. Translation runs before the
operation's schema validates and before anything is planned, hashed or authorized, so every later step sees the internal
id: an idempotency key given for one form of a call replays for the other, and what the plan stores is the internal id. A
value ``public_ids.resolve`` does not know passes through unchanged, with the behaviour and the error that argument has
today.

Which positions are ids is read from the argument names and from the schema:

* the Task id fields of the Task operations and the Project moves (``task_id``, ``task_ids``, ``parent_id``, ``blocked_by``,
  ``assignee_ids``, ``assignee_id``, ``worker_ids``, ``worker_id``, ``related_task``) -- an IDENTITY string cannot be told
  from a name by its schema alone, so they are named here;
* the timeline ids a filing removes, answers or drops (``entry_id``, ``question_id``), the Signoff ids and references
  (``signoff_id``, ``previous_review_id``, ``link_id``, ``supersedes_signoff_id``) and the submission an intake operation
  handles (``submission_id``, which an inbox item and ``signoffs_get`` show as the submission's public id);
* every other field whose name ends in ``_id`` or ``_ids`` (``outcome_id``, ``agent_id``, an extension's ``site_id``),
  whatever its schema says: outputs show every internal id as its public id, so an agent types one back wherever an id
  goes, and a plain-string schema (``IDENTITY``) cannot say which positions those are. Only a registered public id
  changes, so an outside id (a model, a calendar, a message) passes on as it was given;
* a ``document_id`` typed as plain text (``context_get``) is one of those fields with a limit: an older document may
  have an id of its own that reads like a public id. A value that is some document's own id stays as it was given, and
  the read, which knows its scope, refuses it when it also names another document. A name of another kind stays too;
* every field whose schema accepts a ``format: uuid`` (all of them accept a public id too, see ``plans.UUID``), a bare
  ``id`` included: a uuid-typed ``id`` names a record that exists (the table row a write patches; inserting omits it).
  A bare ``id`` typed as plain text is never rewritten: that is where a caller chooses a new record's id (a new Task, a
  batch item), and a chosen id must never be rewritten;
* the ``id`` of a reference object that states its own ``type`` (a note reference, a timeline item, a viewbox item), and
  the ``id`` of every reference the operation declares with a fixed kind (``Ref(('report_task',), kind='task')``: a
  report's Task, which carries no ``type`` because the declaration already says what it names);
* the ``message_id`` of a ``note_refs`` item (the owner note an acknowledgement names) and the ``reply_id`` of a
  ``dispositions`` item (the reply that answered a clause). Only inside these lists: any other ``message_id`` is a
  provider's own id (mail, chat, the source of a relayed statement) and is never rewritten;
* an ``inbox_resolve`` item's ``reply_id``, ``next_actor_id``, ``evidence.id``, ``ref.id`` and ``rule.id``. The item's ``task_id``
  and every other Task id are translated by name already, and the item's ``ref`` states its own ``type``. A receipt
  item's ID is the receipt's public name, which ``resolve_receipt_id`` takes, so it is left as given.

Nothing else is touched: an opaque payload (a cell, a JSON field) is not walked, so a cell whose text happens to read like
a public id keeps its text."""

from __future__ import annotations

from collections.abc import Mapping

from qorqut_operations.records import public_ids

TASK_ID_FIELDS = frozenset({"task_id", "task_ids", "parent_id", "blocked_by", "assignee_ids", "assignee_id", "worker_ids",
                            "worker_id", "related_task"})
TIMELINE_ID_FIELDS = frozenset({"entry_id", "question_id"})
SIGNOFF_ID_FIELDS = frozenset({"signoff_id", "previous_review_id", "link_id", "supersedes_signoff_id"})
# A submission is a record of its own: the inbox item and signoffs_get name it by public id, and the handling operations
# accept that same id, so it is translated wherever an argument calls it ``submission_id``.
SUBMISSION_ID_FIELDS = frozenset({"submission_id"})
# A Project is always one the caller read, never one it is creating, so its id is translated wherever it sits -- also inside
# a reference whose schema types it as a plain string (a focus or source reference: {type, id, project_id}).
PROJECT_ID_FIELDS = frozenset({"project_id", "review_project_id"})
ID_FIELDS = TASK_ID_FIELDS | TIMELINE_ID_FIELDS | SIGNOFF_ID_FIELDS | SUBMISSION_ID_FIELDS | PROJECT_ID_FIELDS
# Any other argument named like an id: every output shows ids as public ids, so these get one typed back.
ID_SUFFIXES = ("_id", "_ids")
# The list arguments whose items name records in positions of their own: a list name maps to the item fields holding an
# ID, and a dotted name is a nested object field. These names are not in ID_FIELDS: elsewhere a ``message_id`` belongs to
# a mail or chat provider, or to the source of a relayed statement. Only fields the item schema declares are translated,
# so this adds no translation to an operation that has no such field.
LIST_ITEM_ID_FIELDS = {
    "note_refs": ("message_id",),
    "dispositions": ("reply_id",),
    "items": ("reply_id", "next_actor_id", "evidence.id", "ref.id", "rule.id"),
}
# A reference object states the kind it names, so its own ``id`` is an existing record even though its name is bare.
REFERENCE_FIELDS = ("type", "id")
# The public ID kind of an inbox event, whose stored target is its integer ID as text. A schema position that takes an
# event ID says so with ``x-record``: argument names cannot, since calendar and CRM have event ids of their own.
INBOX_EVENT_KIND = "inbox_event"


def inbox_event_id(connection, value):
    """The integer inbox event ID the string ``value`` names, or ``value`` itself when it names none. A public ID is
    looked up first; digits that name no public ID are the internal ID. (A JSON integer is never looked up.)"""
    if public_ids.is_public(value):
        row = connection.execute("SELECT target FROM public_ids WHERE kind=? AND id=? COLLATE NOCASE",
                                 (INBOX_EVENT_KIND, value)).fetchone()
        if row is not None:
            return int(row[0])
    if value.isascii() and value.isdigit() and value[0] != "0" and len(value) <= 18:
        return int(value)
    return value


def translate(connection, schema, arguments, references=None):
    """``arguments`` with every public name replaced by the internal id it resolves to; a value that resolves to nothing
    is left exactly as given. ``references`` is the operation's declared ``complete_references``: the ``id`` of a
    reference it declares with a fixed kind names that kind of record, wherever the declaration puts it."""
    if not isinstance(arguments, Mapping):
        return arguments
    return _declared(connection, _value(connection, schema, arguments, None), references)


def _value(connection, schema, value, name):
    if isinstance(value, Mapping):
        return _object(connection, schema, value)
    if isinstance(value, list):
        items = schema.get("items") if isinstance(schema, Mapping) else None
        values = [_value(connection, items, item, name) for item in value]
        fields = tuple(field for field in LIST_ITEM_ID_FIELDS.get(name, ())
                       if field.partition(".")[0] in _properties(items))
        if fields:
            return [_listed(connection, item, fields) for item in values]
        return values
    if isinstance(value, str) and isinstance(schema, Mapping) and schema.get("x-record") == INBOX_EVENT_KIND:
        return inbox_event_id(connection, value)
    if isinstance(value, str) and _names_record(name, schema):
        if name == "document_id" and not _takes_uuid(schema):
            return _document(connection, value)
        return _resolved(connection, value)
    return value


def _document(connection, value):
    """The stored id of the document ``value`` names, or ``value`` itself when it is already some document's own id."""
    if connection.execute("SELECT 1 FROM documents WHERE id=?", (value,)).fetchone() is not None:
        return value
    return _resolved(connection, value, "record")


def _listed(connection, item, fields):
    """One item of a list argument with each named field translated; a dotted field names a nested object field, and a
    value that is not an object or not a string is left exactly as given."""
    if not isinstance(item, Mapping):
        return item
    for field in fields:
        head, _, rest = field.partition(".")
        if not rest:
            if isinstance(item.get(head), str):
                item = {**item, head: _resolved(connection, item[head])}
            continue
        nested = item.get(head)
        if isinstance(nested, Mapping) and isinstance(nested.get(rest), str):
            item = {**item, head: {**nested, rest: _resolved(connection, nested[rest])}}
    return item


def _object(connection, schema, values):
    properties = _properties(schema)
    if not properties:
        # An object position with no declared properties is an opaque payload (a row's cells, a JSON field): it names no
        # record, so it keeps every value it holds.
        return values
    reference = all(field in values and isinstance(values[field], str) for field in REFERENCE_FIELDS) and \
        all(field in properties for field in REFERENCE_FIELDS)
    if reference:
        return {key: _resolved(connection, item) if key == "id" else _value(connection, properties.get(key), item, key)
                for key, item in values.items()}
    return {key: _value(connection, properties.get(key), item, key) for key, item in values.items()}


def _properties(schema) -> Mapping:
    """The property schemas of one object position, over every branch of a ``oneOf``/``anyOf``/``allOf``."""
    if not isinstance(schema, Mapping):
        return {}
    properties = dict(schema.get("properties") or {})
    for keyword in ("oneOf", "anyOf", "allOf"):
        for branch in schema.get(keyword) or ():
            properties.update(_properties(branch))
    return properties


def _names_record(name, schema) -> bool:
    if name in ID_FIELDS:
        return True
    if name is None:
        return False
    # A plain-text bare ``id`` is where a caller chooses a new record's id; only a uuid-typed one, or the reference form
    # above, names a record that exists.
    if name == "id":
        return _takes_uuid(schema)
    return name.endswith(ID_SUFFIXES) or _takes_uuid(schema)


def _takes_uuid(schema) -> bool:
    if not isinstance(schema, Mapping):
        return False
    if schema.get("format") == "uuid":
        return True
    return any(_takes_uuid(branch) for keyword in ("oneOf", "anyOf", "allOf") for branch in schema.get(keyword) or ())


def _resolved(connection, value, kind=None):
    """The stored id ``value`` names, when it names a record of ``kind`` (any kind when none is declared). A receipt has no
    other id than its public one: what stands behind it is a key, which ``resolve_receipt_id`` reads."""
    found = public_ids.resolve(connection, value)
    return value if found is None or found[0] == "receipt" or (kind is not None and found[0] != kind) else found[1]


def _declared(connection, arguments, references):
    """``arguments`` with the id at each reference the operation declares with a fixed kind translated to the stored id
    of that kind. A declaration whose kind is not fixed (a reference that states its own ``type``) is left to the walk."""
    for ref in getattr(references, "refs", ()):
        if ref.kind is not None:
            arguments = _holding(connection, arguments, ref.path, ref.kind, ref.id_key)
    return arguments


def _holding(connection, value, path, kind, id_key):
    """``value`` with every reference at ``path`` holding the id of a record of ``kind``."""
    if not path:
        if not isinstance(value, Mapping):
            return value
        identity = value.get(id_key)
        if not isinstance(identity, str):
            return value
        stored = _resolved(connection, identity, kind)
        return value if stored == identity else {**value, id_key: stored}
    head, rest = path[0], path[1:]
    if head == "*" and isinstance(value, list):
        return [_holding(connection, item, rest, kind, id_key) for item in value]
    if isinstance(value, Mapping) and head in value:
        return {**value, head: _holding(connection, value[head], rest, kind, id_key)}
    return value


__all__ = ["ID_FIELDS", "ID_SUFFIXES", "PROJECT_ID_FIELDS", "SIGNOFF_ID_FIELDS", "SUBMISSION_ID_FIELDS", "TASK_ID_FIELDS",
           "TIMELINE_ID_FIELDS", "translate"]
