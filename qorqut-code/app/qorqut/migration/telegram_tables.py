"""The one-time offline adoption of Telegram's tables into the extension contract.

A store made while Telegram was selected as a host extension carries the bridge's nine ``telegram_`` tables in its target
identity, in the form they last shipped: with foreign keys to ``principals`` and ``signoffs`` and one trigger that counts a
JSON envelope with ``json_each``. The extension contract refuses both (rule 11), so the tables are declared again as one
storage contribution without them (``qorqut_telegram.tables``), and this command rewrites the store's tables in that shape
once, keeping every row, every rowid and the store's target identity coherent.

Run ``python -m qorqut.migration.telegram_tables inspect|apply --instance-root ROOT [--component NAME=PATH]
[--extensions-config FILE]`` with the service stopped. Where Telegram's package is not installed (a release carries it as its
built-in folder), ``--component app=PATH`` is needed: the folder is found beside the app, as a start finds it.

``inspect`` is read-only. It recognises the store as the predecessor of this adoption (the frozen Telegram storage is still
composed and the store's record has no row for it), as the target (the record names ``telegram``; nothing to do) or as
neither, which is refused with what differs. It also prints the row count of each of the nine tables.

``apply`` requires exclusive instance ownership (``InstanceOwnership``, as the upgrade does), rechecks the exact predecessor,
publishes a verified private copy of the store as its way back, and then, in one ``BEGIN IMMEDIATE`` transaction: drops the
indexes and triggers of the nine tables, renames the tables aside with ``legacy_alter_table`` on and foreign keys off, runs
the new ``CREATE TABLE`` statements, copies every row with its rowid, drops the renamed tables, and makes the indexes and
triggers again. The row count and a digest of every row (all columns, in rowid order) must be exactly what they were before
the first drop, and ``PRAGMA foreign_key_check`` must find nothing; then the record row is written and the target identity
read back. Any failure rolls back every statement: the store stays as it was, and the copy is the way back (there is no
backward transform). A store already at the target is a validated no-op and no copy is made.

The command composes nothing of Telegram's code: the predecessor and target assemblies are the store's own selection
(``--extensions-config``, empty without it) over what the store records, plus the frozen storage and the declaration.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import re
import sqlite3
import sys

from qorqut_operations.contracts import DomainError, canonical_bytes, canonical_hash
from qorqut_operations.storage.assembly import AssemblyError
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.inventory import compile_target

from qorqut.bootstrap import agentic_migration as migration
from qorqut.bootstrap import extension_tables as making
from qorqut.composition import extension_tables as record
from qorqut.composition import retired_storage
from qorqut.composition.assembly import host_assembly
from qorqut.extensions import NO_EXTENSIONS
from qorqut.instance_paths import InstancePathError
from qorqut.service.changes import ChangeFeed
from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments

ID = "telegram"
NAME = "telegram-tables-1"
ATTEMPT = "telegram-tables"
# The owners of the frozen storage this adoption replaces.
FROZEN_OWNERS = frozenset(item.owner for item in retired_storage.GROUPS[ID])
CREATED = re.compile(r"^CREATE (?:UNIQUE )?(TABLE|INDEX|TRIGGER) ([a-z][a-z0-9_]*)")


def _split(declaration):
    """``(table statements, other statements)`` of the declaration, each in its declared order."""
    tables, objects = [], []
    for statement in declaration.SCHEMA:
        match = CREATED.match(statement)
        if match is None:
            raise DomainError("invalid_installation", "A statement of Telegram's declaration is not a CREATE of a table, "
                              "an index or a trigger")
        (tables if match.group(1) == "TABLE" else objects).append(statement)
    return tuple(tables), tuple(objects)


def _declare(module):
    """Take ``module`` (``qorqut_telegram.tables``) as the declaration this command adopts."""
    global declaration, TABLE_STATEMENTS, OTHER_STATEMENTS, TABLES, RECORD_ROW
    declaration = module
    TABLE_STATEMENTS, OTHER_STATEMENTS = _split(module)
    TABLES = tuple(CREATED.match(statement).group(2) for statement in TABLE_STATEMENTS)
    RECORD_ROW = record.row_of(ID, module.VERSION, (module.contribution(),))
    _declared_objects.cache_clear()


def _from_folder(paths):
    """Telegram's declaration from its built-in folder, found as a start finds it: beside the ``app`` component
    (``extension_registry.extension_roots``). A release carries Telegram as that folder, not as an installed package, so
    the folder's ``code/`` goes on the import path here, after everything already there."""
    from qorqut import extension_registry as registry
    if importlib.util.find_spec("qorqut_telegram") is not None:
        raise DomainError("invalid_installation", "An installed qorqut_telegram package without the table declaration "
                          "hides Telegram's built-in folder; remove it from this Python environment")
    try:
        root = next(folder for folder, delivery in registry.extension_roots(paths) if delivery == registry.BUILT_IN)
    except InstancePathError:
        raise DomainError("invalid_configuration", "Telegram's code was not found: give --component app=<the app "
                          "folder>, beside which its built-in folder is") from None
    code = root / ID / registry.CODE_FOLDER
    if not (code / "qorqut_telegram" / "tables.py").is_file():
        raise DomainError("invalid_configuration", "Telegram's built-in folder was not found beside the app component")
    sys.path.append(str(code))
    return importlib.import_module("qorqut_telegram.tables")


# The declaration is imported here when its package is on the import path (a checkout, the tests); otherwise ``main``
# takes it from the built-in folder once the instance's paths are known.
declaration = TABLE_STATEMENTS = OTHER_STATEMENTS = TABLES = RECORD_ROW = None


@functools.cache
def _declared_objects():
    """The exact ``{(kind, name)}`` set the declaration creates: everything the rebuild may drop and make again."""
    return frozenset(record.check_statements(ID, declaration.SCHEMA))


try:
    _declare(importlib.import_module("qorqut_telegram.tables"))
except ImportError:
    pass


# -- the transition ----------------------------------------------------------------------------------------------


def _target_tables(current, row):
    """``current`` (``extension_tables.recorded``) with the frozen Telegram storage taken out and Telegram's record row in
    the place the record gives it: after the other retired storage and the record table, among the rows in id order."""
    row_contribution = record.contribution_of(row)
    kept = tuple(item for item in current if getattr(item, "owner", None) not in FROZEN_OWNERS)
    retired = tuple(item for item in kept if getattr(item, "owner", None) in retired_storage.OWNERS)
    record_table = next((item for item in kept if getattr(item, "owner", None) == record.RECORD_OWNER),
                        record.record_contribution())
    rows = {getattr(item, "owner", None): item for item in kept
            if getattr(item, "owner", None) not in retired_storage.OWNERS
            and getattr(item, "owner", None) != record.RECORD_OWNER}
    rows[row_contribution.owner] = row_contribution
    return (*retired, record_table, *(rows[owner] for owner in sorted(rows)))


def _phase(tables):
    """``"frozen"`` while the store still carries the frozen Telegram storage, ``"record"`` once its row is recorded, and
    ``None`` for a store that carries neither (it never had these tables and is no part of this adoption)."""
    owners = {getattr(item, "owner", None) for item in tables}
    if FROZEN_OWNERS & owners:
        return "frozen"
    return "record" if record.owner_of(ID) in owners else None


def transition(selection, tables):
    """``(transition, row)`` for the store whose record is ``tables``: the frozen Telegram storage before, its declared row
    after, and every rewritten object named so ``_additions`` refuses anything else."""
    row = dict(RECORD_ROW)
    try:
        predecessor = host_assembly(ChangeFeed(), selection, tables=tables)
        target = host_assembly(ChangeFeed(), selection, tables=_target_tables(tables, row))
        before, after = compile_target(predecessor), compile_target(target)
    except (AssemblyError, sqlite3.Error) as exc:
        raise DomainError("invalid_installation", "The store's composition and Telegram's declared tables cannot be "
                          "composed together: " + str(exc)) from None
    rewrite = frozenset(_declared_objects())
    return migration._Transition(selection, predecessor, target, (), migration._additions(before, after, rewrite),
                                 before, after, name=NAME), row


# -- the rebuild -------------------------------------------------------------------------------------------------


def _signatures(connection):
    """``{table: (row count, sha256 of every row)}``: each row's values in column order, in rowid order."""
    found = {}
    for table in TABLES:
        rows = connection.execute(f'SELECT rowid, * FROM "{table}" ORDER BY rowid').fetchall()
        digest = hashlib.sha256()
        for row in rows:
            digest.update(canonical_bytes(list(row)))
        found[table] = (len(rows), digest.hexdigest())
    return found


def _columns(connection, table):
    return tuple(row[1] for row in connection.execute(f'PRAGMA table_info("{table}")'))


def _objects_on(connection):
    """``(kind, name)`` of every index and trigger on the nine tables, in name order; auto indexes have no statement."""
    placeholders = ", ".join("?" * len(TABLES))
    return [tuple(row) for row in connection.execute(
        f"SELECT type, name FROM sqlite_master WHERE type IN ('index','trigger') AND sql IS NOT NULL "
        f"AND tbl_name IN ({placeholders}) ORDER BY type, name", TABLES)]


def _rebuild(connection):
    """Rewrite the nine tables in the declared shape, keeping every row and rowid, inside the caller's transaction."""
    before = _signatures(connection)
    for kind, name in _objects_on(connection):
        connection.execute(f'DROP {kind.upper()} "{name}"')
    renames = {table: f"telegram_rebuild_{number}" for number, table in enumerate(TABLES, 1)}
    for table, aside in renames.items():
        connection.execute(f'ALTER TABLE "{table}" RENAME TO "{aside}"')
    for statement in TABLE_STATEMENTS:
        connection.execute(statement)
    for table, aside in renames.items():
        if _columns(connection, aside) != _columns(connection, table):
            raise DomainError("unsupported_schema", f"The table {table} does not keep the columns it had; the store is "
                              "not the recognised predecessor of this adoption")
        columns = ", ".join(f'"{column}"' for column in _columns(connection, table))
        connection.execute(f'INSERT INTO "{table}" (rowid, {columns}) SELECT rowid, {columns} FROM "{aside}"')
    for aside in renames.values():
        connection.execute(f'DROP TABLE "{aside}"')
    for statement in OTHER_STATEMENTS:
        connection.execute(statement)
    after = _signatures(connection)
    if after != before:
        raise DomainError("unsupported_schema", "The rebuilt tables do not hold the rows they held before; no changes made",
                          details={"tables": [table for table in TABLES if after[table] != before[table]]})
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise DomainError("unsupported_schema", "The rebuilt tables contain invalid references; no changes made")


def _inside(connection, row):
    """The record table first when the store has none, then the rebuild, then the record row it adopts."""
    found = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if record.RECORD_TABLE not in found:
        connection.execute(record.RECORD_DDL)
    _rebuild(connection)
    connection.execute(
        f"INSERT INTO {record.RECORD_TABLE} (id, version, contribution) VALUES (:id, :version, :contribution) "
        "ON CONFLICT(id) DO UPDATE SET version = excluded.version, contribution = excluded.contribution", row)


def _foreign_keys_off(connection):
    """Before the transaction: SQLite ignores a change of ``foreign_keys`` inside one, and a rename must not rewrite the
    references of the old tables or of the ones being made."""
    connection.execute("PRAGMA foreign_keys = OFF")
    connection.execute("PRAGMA legacy_alter_table = ON")


def _settings_back(connection):
    connection.execute("PRAGMA legacy_alter_table = OFF")
    connection.execute("PRAGMA foreign_keys = ON")


# -- the command -------------------------------------------------------------------------------------------------


def _counts(source):
    """``{table: rows}`` of the nine tables, read only: from an open connection or the store's path."""
    if isinstance(source, sqlite3.Connection):
        return {table: source.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] for table in TABLES}
    connection = migration._connect(Path(source), "ro")
    try:
        connection.execute("PRAGMA query_only = ON")
        return {table: connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] for table in TABLES}
    finally:
        connection.close()


def inspect(paths, selection=NO_EXTENSIONS):
    """Read-only: the state of the store for this adoption, the differences when it is neither, and the nine row counts."""
    tables = migration._recorded_tables(paths)
    phase = _phase(tables)
    if phase is None:
        raise DomainError("unsupported_schema", "The store carries none of Telegram's nine tables; it is not the "
                          "predecessor of this adoption and nothing is changed")
    found, row = transition(selection, tables)
    observation = migration._observation(paths, found)
    if observation["state"] not in ("predecessor", "target"):
        raise DomainError("unsupported_schema", "The store is neither the predecessor nor the target of the Telegram "
                          "tables adoption; no changes made", details={"state": observation["state"],
                                                                       "identity": observation["identity"],
                                                                       "problems": observation["problems"]})
    # With Telegram's row recorded, the predecessor and the target are the same composition (the row's declaration is the
    # declaration), so the recognised name is the store's: it is the target.
    report = migration._static_report(paths, found)
    report.update(state="target" if phase == "record" else "predecessor",
                  counts=_counts(migration._database_path(paths)))
    return report


def apply(paths, selection=NO_EXTENSIONS):
    """Adopt the frozen Telegram storage into the store's record, offline, under the instance lifetime lock."""
    tables = migration._recorded_tables(paths, untouched=True)
    if _phase(tables) is None:
        raise DomainError("unsupported_schema", "The store carries none of Telegram's nine tables; it is not the "
                          "predecessor of this adoption and nothing is changed")
    found, row = transition(selection, tables)
    body = migration._plan_body(paths, found)
    validated = {**body, "plan_digest": canonical_hash(body)}

    def readback(source):
        return host_assembly(ChangeFeed(), selection, tables=record.recorded(source))

    if found.predecessor.target == found.target.target:
        # The store already records the declaration (a run that stopped after its commit): it is opened, nothing is written,
        # no copy is made, and the instance lifetime lock is not needed for a store this command changes nothing in.
        Database(paths.database, assembly=readback(paths.database)).open_existing().close()
        return migration._report(paths, found, validated, applied=False, already_migrated=True, backup=None)
    return migration._apply_transition(paths, found, validated, backup=making.copy_for(paths, ATTEMPT),
                                        inside=lambda connection: _inside(connection, row), readback=readback,
                                        before_transaction=_foreign_keys_off, after_transaction=_settings_back)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["inspect", "apply"])
    add_instance_arguments(parser)
    parser.add_argument("--extensions-config", type=Path)
    options = parser.parse_args(argv)
    try:
        paths = instance_paths_from_arguments(options, required=())
        if declaration is None:
            _declare(_from_folder(paths))
        extensions = NO_EXTENSIONS
        if options.extensions_config is not None:
            from qorqut.extensions import select
            from qorqut.installation import extensions_configuration
            extensions = select(extensions_configuration(options.extensions_config)["extensions"])
        result = inspect(paths, extensions) if options.command == "inspect" else apply(paths, extensions)
        response, status = {"ok": True, "result": result}, 0
    except DomainError as error:
        response, status = {"ok": False, "error": error.to_dict()}, 1
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
        response, status = {"ok": False, "error": {"code": "invalid_request", "message": str(error)}}, 1
    sys.stdout.write(json.dumps(response) + "\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())