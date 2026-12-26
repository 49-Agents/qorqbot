"""Tables of an extension's own: their statements are checked in a disposable database, and the store records them.

The record is one canonical row per extension in a table that exists only once an extension has tables."""
import json
import os
from pathlib import Path
import re
import sqlite3

from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_operations.history_exports import HistoryContribution, PRIVATE_EXCLUDED, TableClassification
from qorqut_operations.history_exports.fields import NAME as HISTORY_TABLE_NAME
from qorqut_operations.storage.assembly import AssemblyError, StorageContribution
from qorqut_operations.storage.specs import TableSpec
from qorqut_operations.storage.sqlfunctions import install_sql_functions

from qorqut.extensions import EXTENSION_ID
from . import retired_storage

RECORD_TABLE = RECORD_OWNER = "extensiontables"
# Part of the identity of every store that has the table.
RECORD_DDL = ("CREATE TABLE extensiontables (id TEXT PRIMARY KEY NOT NULL, version TEXT NOT NULL, "
              "contribution TEXT NOT NULL)")
FORMAT = 1
SAME, ADDS = "same", "adds"
# The ``reason`` in the details of a refusal.
CHANGES_MADE, NOT_NAMED, TAKEN = "changes_made_tables", "not_named", "name_taken"

_CREATED = {sqlite3.SQLITE_CREATE_TABLE: "table", sqlite3.SQLITE_CREATE_INDEX: "index",
            sqlite3.SQLITE_CREATE_TRIGGER: "trigger"}
_REFUSED = {getattr(sqlite3, "SQLITE_" + action): text for action, text in {
    "SELECT": "a SELECT", "ATTACH": "ATTACH", "DETACH": "DETACH", "PRAGMA": "PRAGMA", "TRANSACTION": "a transaction",
    "SAVEPOINT": "a savepoint", "CREATE_VIEW": "a view", "CREATE_TEMP_VIEW": "a view",
    "CREATE_TEMP_TABLE": "a temporary table", "CREATE_TEMP_INDEX": "a temporary index",
    "CREATE_TEMP_TRIGGER": "a temporary trigger", "CREATE_VTABLE": "a virtual table", "DELETE": "a delete",
    "INSERT": "an insert", "UPDATE": "an update", "ALTER_TABLE": "ALTER TABLE", "REINDEX": "REINDEX",
    "ANALYZE": "ANALYZE", "RECURSIVE": "a recursive query"}.items()}
_ASCII_LOWER = {code: code + 32 for code in range(ord("A"), ord("Z") + 1)}


def _invalid(message, details=None):
    return DomainError("invalid_installation", message, details=details)


def _refused(ext_id, note, reason=None, kind=None, name=None):
    return _invalid(f"The tables of {ext_id} are refused: {note}",
                    {"reason": reason, "kind": kind, "name": name} if reason else None)


def _require_id(ext_id, message="Tables need an extension id"):
    if not isinstance(ext_id, str) or not EXTENSION_ID.fullmatch(ext_id):
        raise _invalid(message)


def _fold(name):
    """The name as SQLite compares it: only ASCII letters lose their case."""
    return name.translate(_ASCII_LOWER) if isinstance(name, str) else name


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def _objects(connection):
    return {(kind, name): table for kind, name, table in connection.execute(
        "SELECT type, name, tbl_name FROM sqlite_master WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\'")}


def _action_note(action, name, database):
    if database == "temp":
        return "it holds a temporary object"
    if database not in (None, "main"):
        return f"it uses the database {database}"
    if action in _REFUSED:
        return "it holds " + _REFUSED[action]
    return f"it uses {name}, which is not a table of its own" if name else "it holds a statement that is not allowed"


def _create(ext_id, number, connection, statement, own):
    """Runs one statement if it creates one object of the extension's own; returns the object's ``(kind, name)``."""
    prefix, named, problems = ext_id + "_", [], []

    def authorize(action, name, target, database, _trigger):
        tables = own | {made for kind, made in named if kind == "table"}
        kind = _CREATED.get(action) if database == "main" else None
        reason = ()
        if kind:
            # What SQLite makes by itself for a key or AUTOINCREMENT.
            if name == "sqlite_sequence" and kind == "table" or (
                    kind == "index" and name.startswith("sqlite_") and target in tables):
                return sqlite3.SQLITE_OK
            if not name.startswith(prefix) or not re.fullmatch("[a-z][a-z0-9_]*", name):
                note, reason = f"the {kind} {name} is not named {prefix}...", (NOT_NAMED, kind, name)
            elif kind != "table" and target not in tables:
                note = f"the {kind} {name} is on {target}, which is not a table of its own"
            else:
                named.append((kind, name))
                return sqlite3.SQLITE_OK
        elif action == sqlite3.SQLITE_FUNCTION or database == "main" and (
                action == sqlite3.SQLITE_READ and name in tables
                or action == sqlite3.SQLITE_REINDEX and ("index", name) in named
                or name == "sqlite_master" and action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_READ)):
            return sqlite3.SQLITE_OK
        else:
            note = _action_note(action, name, database)
        problems.append((note, *reason))
        return sqlite3.SQLITE_DENY

    before, failure = _objects(connection).keys(), None
    connection.set_authorizer(authorize)
    try:
        connection.execute(statement)
    except (sqlite3.Error, sqlite3.Warning) as exc:
        failure = f"it does not run alone ({exc})"
    finally:
        connection.set_authorizer(None)
    if not problems and not failure and (len(named) != 1 or _objects(connection).keys() - before != set(named)):
        failure = "it does not create exactly the one object it names"
    if problems or failure:
        note, *reason = problems[0] if problems else (failure,)
        raise _refused(ext_id, f"statement {number}: {note}", *reason)
    return named[0]


def check_statements(ext_id, statements):
    """``{(type, name): table}`` of what the statements create; refuses anything but the extension's own objects."""
    _require_id(ext_id)
    statements = tuple(statements)
    if not statements:
        raise _refused(ext_id, "it declares no statement")
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        install_sql_functions(connection)
        connection.execute("PRAGMA foreign_keys = OFF")
        own = set()
        for number, statement in enumerate(statements, 1):
            if not isinstance(statement, str) or not statement.strip():
                raise _refused(ext_id, f"statement {number} is not SQL text")
            kind, name = _create(ext_id, number, connection, statement, own)
            if kind == "table":
                if not HISTORY_TABLE_NAME.fullmatch(name):
                    raise _refused(ext_id, f"the table name {name} is longer than a table name may be")
                own.add(name)
        for table in sorted(own):
            foreign = {_fold(row[2]) for row in connection.execute(f"PRAGMA foreign_key_list({_quoted(table)})")} - own
            if foreign:
                raise _refused(ext_id, f"the table {table} refers to {', '.join(sorted(foreign))}, "
                                       "which is not a table of its own")
        _check_triggers(ext_id, connection, own)
        return _objects(connection)
    finally:
        connection.close()


def _check_triggers(ext_id, connection, own):
    """Prepares every write to every own table, which has SQLite authorize the bodies of the triggers it fires."""
    problems = []

    def authorize(action, name, _column, database, trigger):
        # A trigger body names tables as it was written.
        name = _fold(name)
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION) or database == "main" and name in own and action in (
                sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_READ):
            return sqlite3.SQLITE_OK
        problems.append((trigger, _action_note(action, name, database)))
        return sqlite3.SQLITE_DENY

    writes = []
    for table in sorted(own):
        target = _quoted(table)
        columns = [_quoted(row[1]) for row in connection.execute(f"PRAGMA table_info({target})")]
        writes += [(table, f"EXPLAIN {write}") for write in (
            f"INSERT INTO {target} DEFAULT VALUES", f"DELETE FROM {target}",
            *(f"UPDATE {target} SET {column} = {column}" for column in columns))]
    connection.set_authorizer(authorize)
    try:
        for table, write in writes:
            connection.execute(write).fetchall()
    except sqlite3.Error as exc:
        if not problems:
            raise _refused(ext_id, f"a write to {table} does not prepare alone ({exc})") from None
        trigger, note = problems[0]
        raise _refused(ext_id, f"the trigger {trigger}: {note}" if trigger else f"a write to {table}: {note}") from None
    finally:
        connection.set_authorizer(None)


def judge(ext_id, version, declared, tables):
    """``(SAME, None)`` or ``(ADDS, row to record)`` for declared contributions against the recorded ones (``tables``).

    An update may only add statements; a declaration that is the start of the record (an older version) changes nothing."""
    declared = tuple(declared)
    if not declared:
        return SAME, None
    row = row_of(ext_id, version, declared)
    new = contribution_of(row)
    old = next((item for item in tables if getattr(item, "owner", None) == owner_of(ext_id)), None)
    if old is None:
        return ADDS, row
    now, before = tuple(new.schema), tuple(old.schema)
    common = min(len(now), len(before))
    if now[:common] != before[:common]:
        raise _refused(ext_id, "its statements are not the ones it made its tables with, followed by new ones; an update "
                               "can only add tables, indexes and triggers", CHANGES_MADE)
    made = [_fold(name) for kind, name in check_statements(ext_id, now[:common]) if kind == "table"]

    def specified(contribution):
        specs, fixed = ({_fold(name): value for name, value in part.items()}
                        for part in (contribution.tables, contribution.immutable_fields))
        return [(specs.get(name), frozenset(fixed.get(name, ()))) for name in made]

    if specified(new) != specified(old):
        raise _refused(ext_id, "it changes the specification of a table it made before", CHANGES_MADE)
    return (ADDS, row) if len(now) > common else (SAME, None)


def first_taken(ext_id, statements, recorded_statements, objects):
    """The first new ``(kind, name)`` whose name is among the store's ``objects`` (such pairs), a table first, or None."""
    taken = {_fold(name) for _kind, name in objects}
    earlier = check_statements(ext_id, recorded_statements) if recorded_statements else {}
    new = check_statements(ext_id, statements).keys() - earlier.keys()
    return min((item for item in new if _fold(item[1]) in taken), key=lambda item: (item[0] != "table", item), default=None)


def owner_of(ext_id):
    return f"extension.{ext_id}"


def row_of(ext_id, version, contributions):
    """The canonical record row (id, version, contribution as JSON text) of an extension's storage contributions."""
    _require_id(ext_id)
    if not isinstance(version, str) or not version:
        raise _refused(ext_id, "it has no version")
    statements, tables, immutable = [], {}, {}
    for item in contributions:
        if type(item) is not StorageContribution:
            raise _refused(ext_id, "tables are declared as storage contributions")
        if item.validators or item.required_lifecycles or item.required_tables:
            raise _refused(ext_id, "a contribution with validators, required lifecycles or required tables cannot be "
                                   "recorded")
        if tables.keys() & item.tables.keys():
            raise _refused(ext_id, "a table is declared twice")
        statements += item.schema
        for name, spec in item.tables.items():
            tables[name] = {"keys": list(spec.keys), "scope_column": spec.scope_column, "mutable": spec.mutable,
                            "revision_column": spec.revision_column}
        for name, fields in item.immutable_fields.items():
            immutable[name] = sorted(fields)
    return {"id": ext_id, "version": version, "contribution": canonical_bytes(
        {"format": FORMAT, "statements": statements, "tables": tables, "immutable": immutable}).decode("utf-8")}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _texts(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def contribution_of(row):
    """The checked storage contribution of a record row, which must be exactly what ``row_of`` writes."""
    try:
        ext_id, version, text = row["id"], row["version"], row["contribution"]
    except (KeyError, IndexError, TypeError):
        raise _invalid("A record row holds an id, a version and a contribution") from None
    _require_id(ext_id, "A record row needs an extension id")
    if not isinstance(version, str) or not version:
        raise _refused(ext_id, "its record has no version")
    if not isinstance(text, str):
        raise _refused(ext_id, "its record is not text")
    try:
        payload = json.loads(text, object_pairs_hook=_unique)
    except ValueError:
        raise _refused(ext_id, "its record is not valid JSON") from None
    if not isinstance(payload, dict) or payload.keys() != {"format", "statements", "tables", "immutable"}:
        raise _refused(ext_id, "its record does not have the recorded form")
    if type(payload["format"]) is not int or payload["format"] != FORMAT:
        raise _refused(ext_id, "its record has a format this version does not read")
    if canonical_bytes(payload).decode("utf-8") != text:
        raise _refused(ext_id, "its record is not in canonical form")
    statements, tables, immutable = payload["statements"], payload["tables"], payload["immutable"]
    if not (isinstance(statements, list) and isinstance(tables, dict) and isinstance(immutable, dict)):
        raise _refused(ext_id, "its record does not have the recorded form")
    specs, fields = {}, {}
    for name, spec in tables.items():
        if not (isinstance(spec, dict) and spec.keys() == {"keys", "scope_column", "mutable", "revision_column"}
                and _texts(spec["keys"]) and type(spec["mutable"]) is bool
                and all(spec[key] is None or isinstance(spec[key], str) for key in ("scope_column", "revision_column"))):
            raise _refused(ext_id, f"the table specification of {name} does not have the recorded form")
        specs[name] = TableSpec(**{**spec, "keys": tuple(spec["keys"])})
    for name, columns in immutable.items():
        if not _texts(columns) or columns != sorted(set(columns)):
            raise _refused(ext_id, f"the immutable columns of {name} do not have the recorded form")
        fields[name] = frozenset(columns)
    created = check_statements(ext_id, statements)
    missing = sorted(name for name in specs if ("table", name) not in created)
    if missing:
        raise _refused(ext_id, f"its statements do not create {', '.join(missing)}")
    try:
        return StorageContribution(owner_of(ext_id), specs, fields, tuple(statements))
    except AssemblyError as exc:
        raise _refused(ext_id, str(exc)) from None


def record_contribution():
    return StorageContribution(RECORD_OWNER, schema=(RECORD_DDL,))


def _read(source, read):
    """``read(connection)`` on an open connection as it is, or on a store's path read-only; () for a missing path."""
    if isinstance(source, sqlite3.Connection):
        return read(source)
    path = Path(source).absolute()
    if not os.path.lexists(path):
        return ()
    if not path.is_file() or any(item.is_symlink() for item in (path, *path.parents)):
        raise DomainError("invalid_database", "Existing operational database is missing or crosses a symbolic link")
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only = ON")
        return read(connection)
    except sqlite3.Error as exc:
        raise DomainError("invalid_database", "Existing operational schema cannot be read") from exc
    finally:
        connection.close()


def _record(connection):
    """The ids of the retired extensions the store carries unrecorded, and its record rows (None without a record)."""
    names = (RECORD_TABLE, *retired_storage.MARKERS.values())
    found = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (" + ", ".join("?" * len(names)) + ")", names)}
    rows = (connection.execute(f"SELECT id, version, contribution FROM {RECORD_TABLE} ORDER BY id").fetchall()
            if RECORD_TABLE in found else None)
    return retired_storage.carried(found, [row[0] for row in rows or ()]), rows


def recorded(source):
    """What to compose a store (a connection or a path) with beyond the selection: the retired storage it carries, then
    the record table and the recorded contributions in id order."""
    return _read(source, _recorded)


def _recorded(connection):
    carried, rows = _record(connection)
    retired = retired_storage.contributions(carried)
    if rows is None:
        return retired
    try:
        return (*retired, record_contribution(),
                *(contribution_of(dict(zip(("id", "version", "contribution"), row))) for row in rows))
    except DomainError as exc:
        raise DomainError("invalid_database",
                          "The store's record of extension tables is refused: " + exc.message) from None


def unadopted(source):
    """The ids of the retired extensions whose tables a store carries and its record does not name yet."""
    return _read(source, lambda connection: _record(connection)[0])


def history(assembly):
    """Classifies the record table and the recorded tables of ``assembly`` as not exported."""
    owners = [owner for owner, _ in assembly.schema]
    if RECORD_OWNER not in owners:
        return ()
    reasons = {RECORD_TABLE: "Which tables each extension brought; kept for the store, not authored material."}
    for owner, statements in assembly.schema[owners.index(RECORD_OWNER) + 1:]:
        ext_id = owner.removeprefix("extension.")
        reasons.update((name, f"A table of the extension {ext_id}; what it holds is the extension's own and is not exported.")
                       for kind, name in sorted(check_statements(ext_id, statements)) if kind == "table")
    return (HistoryContribution("host.extension_tables", classifications=tuple(
        TableClassification(name, PRIVATE_EXCLUDED, reason) for name, reason in reasons.items())),)
