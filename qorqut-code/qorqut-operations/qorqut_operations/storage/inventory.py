from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import sqlite3
from types import MappingProxyType

from .assembly import Assembly, AssemblyError
from .sqlfunctions import install_sql_functions

IDENTITY_TABLE = "target_identity"
IDENTITY_DDL = (f"CREATE TABLE \"{IDENTITY_TABLE}\" (id TEXT PRIMARY KEY CHECK (id = 'target'), name TEXT NOT NULL, "
                "version INTEGER NOT NULL, digest TEXT NOT NULL, created_at TEXT NOT NULL)")
MAXIMUM_REPORTED = 8
# (type, name) -> (owner table, the definition as SQLite stored it)
Objects = Mapping[tuple[str, str], tuple[str, str]]


@dataclass(frozen=True)
class CompiledTarget:
    objects: Objects
    columns: Mapping[str, tuple[str, ...]]


def read_objects(connection) -> dict[tuple[str, str], tuple[str, str]]:
    rows = connection.execute("SELECT type, name, tbl_name, sql FROM sqlite_master "
                              "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'")
    return {(kind, name): (owner, definition) for kind, name, owner, definition in rows}


def column_names(connection, table):
    return [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]


def create_objects(connection, assembly):
    connection.execute(IDENTITY_DDL)
    for _, statements in assembly.schema:
        for statement in statements:
            connection.execute(statement)


def compile_target(assembly: Assembly) -> CompiledTarget:
    connection = sqlite3.connect(":memory:")
    try:
        install_sql_functions(connection)
        connection.execute("PRAGMA foreign_keys = OFF")
        create_objects(connection, assembly)
        objects = read_objects(connection)
        columns = {table: tuple(column_names(connection, table)) for table in sorted({owner for owner, _ in objects.values()})}
    except sqlite3.Error as exc:
        raise AssemblyError(f"The composed schema does not compile: {exc}") from exc
    finally:
        connection.close()
    for table, spec in assembly.tables.items():
        if table not in columns:
            raise AssemblyError(f"The composed schema does not create table {table}")
        declared = {*spec.keys, spec.scope_column, spec.revision_column, *assembly.immutable_fields.get(table, ())}
        if lacking := declared - {None, *columns[table]}:
            raise AssemblyError(f"Table {table} lacks declared columns: {', '.join(sorted(lacking))}")
    if missing := [f"{table} (needed by {', '.join(owners)})" for table, owners in sorted(assembly.required_tables.items())
                   if table not in columns]:
        raise AssemblyError("The composed schema lacks tables its contributions require: " + "; ".join(missing))
    return CompiledTarget(MappingProxyType(objects), MappingProxyType(columns))


def differences(expected: Objects, actual: Objects) -> list[str]:
    changed = {key for key in expected.keys() & actual.keys() if expected[key] != actual[key]}
    return [f"{problem} {kind} {name}" for problem, keys in (
        ("missing", expected.keys() - actual.keys()), ("unexpected", actual.keys() - expected.keys()), ("changed", changed))
        for kind, name in sorted(keys)]


def describe(problems: list[str]) -> str:
    more = len(problems) - MAXIMUM_REPORTED
    return "; ".join(problems[:MAXIMUM_REPORTED] + ([f"and {more} more"] if more > 0 else []))
