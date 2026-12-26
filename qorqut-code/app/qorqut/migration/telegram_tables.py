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

import importlib
import importlib.util
from pathlib import Path
import re
import sys

from qorqut_operations.contracts import DomainError

from qorqut.bootstrap import agentic_migration as migration
from qorqut.composition import extension_tables as record
from qorqut.composition import retired_storage
from qorqut.extensions import NO_EXTENSIONS
from qorqut.instance_paths import InstancePathError
from qorqut.service.instance_arguments import instance_paths_from_arguments
from . import _table_adoption as adoption
from ._commands import answer, command_parser

ID = "telegram"
FROZEN_OWNERS = frozenset(item.owner for item in retired_storage.GROUPS[ID])
CREATED = re.compile(adoption.CREATED + "([a-z][a-z0-9_]*)")
# The module qorqut_telegram.tables and what follows from it; None until _declare has run, at import or in main.
declaration = TABLE_STATEMENTS = OTHER_STATEMENTS = TABLES = RECORD_ROW = None


def _declare(module):
    global declaration, TABLE_STATEMENTS, OTHER_STATEMENTS, TABLES, RECORD_ROW
    declaration = module
    TABLE_STATEMENTS, OTHER_STATEMENTS = adoption.split(module.SCHEMA, CREATED, "Telegram's")
    TABLES = tuple(CREATED.match(statement)[2] for statement in TABLE_STATEMENTS)
    RECORD_ROW = record.row_of(ID, module.VERSION, (module.contribution(),))


try:
    _declare(importlib.import_module("qorqut_telegram.tables"))
except ImportError:
    pass


def _from_folder(paths):
    """The declaration from the built-in folder beside the ``app`` component; appends its code folder to ``sys.path``."""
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
    if not (code / "qorqut_telegram/tables.py").is_file():
        raise DomainError("invalid_configuration", "Telegram's built-in folder was not found beside the app component")
    sys.path.append(str(code))
    return importlib.import_module("qorqut_telegram.tables")


def _target_tables(tables):
    """The record's order: retired storage, the record table, then the extensions' rows by owner."""
    retired, held = [], {}
    for item in tables:
        owner = adoption.owner(item)
        if owner in retired_storage.OWNERS and owner not in FROZEN_OWNERS:
            retired.append(item)
        elif owner not in FROZEN_OWNERS:
            held[owner] = item
    table = held.pop(record.RECORD_OWNER, None) or record.record_contribution()
    row = record.contribution_of(RECORD_ROW)
    held[row.owner] = row
    return (*retired, table, *(held[owner] for owner in sorted(held)))


def _transition(selection, tables):
    """``(state, transition)`` of the store whose record is ``tables``."""
    owners = set(map(adoption.owner, tables))
    if not owners & {*FROZEN_OWNERS, record.owner_of(ID)}:
        raise DomainError("unsupported_schema", "The store carries none of Telegram's nine tables; it is not the "
                          "predecessor of this adoption and nothing is changed")
    rewritten = frozenset(record.check_statements(ID, declaration.SCHEMA))
    found = adoption.transition("telegram-tables-1", (selection, tables), (selection, _target_tables(tables)), "Telegram's",
                                lambda before, after: migration._additions(before, after, rewritten))
    # Once the row is recorded both sides are the same composition, so an observation cannot tell them apart.
    return "predecessor" if owners & FROZEN_OWNERS else "target", found


def inspect(paths, selection=NO_EXTENSIONS):
    state, found = _transition(selection, migration._recorded_tables(paths))
    adoption.recognised(paths, found, "the Telegram tables adoption")
    report = migration._static_report(paths, found)
    with adoption.read_only(paths) as connection:
        report.update(state=state, counts={table: adoption.count(connection, table) for table in TABLES})
    return report


def apply(paths, selection=NO_EXTENSIONS):
    _state, found = _transition(selection, migration._recorded_tables(paths, untouched=True))

    def rewrite(connection):
        adoption.rebuild(connection, [(table, table) for table in TABLES], "telegram_rebuild", TABLE_STATEMENTS,
                         OTHER_STATEMENTS, "The table {table} does not keep the columns it had; the store is not the "
                         "recognised predecessor of this adoption")

    return adoption.adopt(paths, found, "telegram-tables", dict(RECORD_ROW), rewrite,
                          paths.database if found.predecessor.target == found.target.target else None)


def main(argv=None):
    parser = command_parser(__doc__)
    parser.add_argument("--extensions-config", type=Path)
    options = parser.parse_args(argv)

    def run():
        paths = instance_paths_from_arguments(options, required=())
        if declaration is None:
            _declare(_from_folder(paths))
        extensions = adoption.configured_extensions(options.extensions_config)
        return (inspect if options.command == "inspect" else apply)(paths, extensions)

    return answer(run)


if __name__ == "__main__":
    raise SystemExit(main())
