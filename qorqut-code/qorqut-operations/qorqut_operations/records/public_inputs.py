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
* every field whose schema accepts a ``format: uuid`` (all of them accept a public id too, see ``plans.UUID``), except a
  bare ``id``: that names a record the caller is about to create (a new table row, a new Task) as often as one it read, and
  a chosen id must never be rewritten;
* the ``id`` of a reference object that states its own ``type`` (a note reference, a timeline item, a viewbox item), and
  the ``id`` of every reference the operation declares with a fixed kind (``Ref(('report_task',), kind='task')``: a
  report's Task, which carries no ``type`` because the declaration already says what it names).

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
# A reference object states the kind it names, so its own ``id`` is an existing record even though its name is bare.
REFERENCE_FIELDS = ("type", "id")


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
        return [_value(connection, items, item, name) for item in value]
    if isinstance(value, str) and _names_record(name, schema):
        return _resolved(connection, value)
    return value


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
    # A bare ``id`` is a chosen new id as often as a reference; only the reference form above rewrites it.
    return name is not None and name != "id" and _takes_uuid(schema)


def _takes_uuid(schema) -> bool:
    if not isinstance(schema, Mapping):
        return False
    if schema.get("format") == "uuid":
        return True
    return any(_takes_uuid(branch) for keyword in ("oneOf", "anyOf", "allOf") for branch in schema.get(keyword) or ())


def _resolved(connection, value, kind=None):
    """The stored id ``value`` names, when it names a record of ``kind`` (any kind when none is declared)."""
    found = public_ids.resolve(connection, value)
    return value if found is None or (kind is not None and found[0] != kind) else found[1]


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


__all__ = ["ID_FIELDS", "PROJECT_ID_FIELDS", "SIGNOFF_ID_FIELDS", "SUBMISSION_ID_FIELDS", "TASK_ID_FIELDS",
           "TIMELINE_ID_FIELDS", "translate"]
