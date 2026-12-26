"""Shared by the one-time rebuilds of an extension's tables, such as telegram_tables."""
from contextlib import closing, contextmanager
import hashlib
import sqlite3

from qorqut_operations.contracts import DomainError, canonical_bytes, canonical_hash
from qorqut_operations.storage.assembly import AssemblyError
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.inventory import compile_target

from qorqut.bootstrap import agentic_migration as migration
from qorqut.bootstrap import extension_tables as making
from qorqut.composition import extension_tables as record
from qorqut.composition.assembly import host_assembly
from qorqut.extensions import NO_EXTENSIONS
from qorqut.service.changes import ChangeFeed

CREATED = r"^CREATE (?:UNIQUE )?(TABLE|INDEX|TRIGGER) "


def split(statements, created, whose):
    """``(table statements, other statements)``, each in declared order."""
    tables, others = [], []
    for statement in statements:
        match = created.match(statement)
        if match is None:
            raise DomainError("invalid_installation", f"A statement of {whose} declaration is not a CREATE of a table, "
                              "an index or a trigger")
        (tables if match[1] == "TABLE" else others).append(statement)
    return tuple(tables), tuple(others)


def owner(item):
    return getattr(item, "owner", None)


def configured_extensions(path):
    if path is None:
        return NO_EXTENSIONS
    from qorqut.extensions import select
    from qorqut.installation import extensions_configuration
    return select(extensions_configuration(path)["extensions"])


def transition(name, before, after, whose, additions):
    """``before`` and ``after`` are each ``(selection, recorded tables)``."""
    try:
        sides = [host_assembly(ChangeFeed(), selection, tables=tables) for selection, tables in (before, after)]
        catalogs = [compile_target(side) for side in sides]
    except (AssemblyError, sqlite3.Error) as exc:
        raise DomainError("invalid_installation", f"The store's composition and {whose} declared tables cannot be "
                          f"composed together: {exc}") from None
    return migration._Transition(after[0], *sides, (), additions(*catalogs), *catalogs, name=name)


def recognised(paths, found, what):
    observation = migration._observation(paths, found)
    if observation["state"] not in ("predecessor", "target"):
        raise DomainError("unsupported_schema", f"The store is neither the predecessor nor the target of {what}; no "
                          "changes made", details={key: observation[key] for key in ("state", "identity", "problems")})
    return observation["state"]


@contextmanager
def read_only(paths):
    with closing(migration._connect(migration._database_path(paths), "ro")) as connection:
        connection.execute("PRAGMA query_only = ON")
        yield connection


def table_names(connection):
    return {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def columns(connection, table):
    return tuple(row[1] for row in connection.execute(f'PRAGMA table_info("{table}")'))


def count(connection, table):
    return connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]


def objects_on(connection, tables):
    """``(kind, name)`` of the objects on ``tables``, without automatic indexes, which have no statement."""
    return [tuple(row) for row in connection.execute(
        f"SELECT type, name FROM sqlite_master WHERE type IN ('index','trigger') AND sql IS NOT NULL "
        f"AND tbl_name IN ({', '.join('?' * len(tables))}) ORDER BY type, name", tables)]


def _signature(connection, table):
    rows, digest = 0, hashlib.sha256()
    for row in connection.execute(f'SELECT rowid, * FROM "{table}" ORDER BY rowid'):
        rows += 1
        digest.update(canonical_bytes(list(row)))
    return rows, digest.digest()


def rebuild(connection, fold, prefix, tables, others, mismatch):
    """Rewrite the tables of ``fold``, pairs of (name in the store, declared name), inside the caller's transaction.

    ``mismatch`` is the refusal of changed columns, a format string over ``source`` and ``table``."""
    before = {table: _signature(connection, source) for source, table in fold}
    for kind, name in objects_on(connection, [source for source, _table in fold]):
        connection.execute(f'DROP {kind.upper()} "{name}"')
    asides = [f"{prefix}_{number}" for number in range(1, len(fold) + 1)]
    for (source, _table), aside in zip(fold, asides):
        connection.execute(f'ALTER TABLE "{source}" RENAME TO "{aside}"')
    for statement in tables:
        connection.execute(statement)
    for (source, table), aside in zip(fold, asides):
        if columns(connection, aside) != columns(connection, table):
            raise DomainError("unsupported_schema", mismatch.format(source=source, table=table))
        listed = ", ".join('"' + column.replace('"', '""') + '"' for column in columns(connection, table))
        connection.execute(f'INSERT INTO "{table}" (rowid, {listed}) SELECT rowid, {listed} FROM "{aside}"')
    for aside in asides:
        connection.execute(f'DROP TABLE "{aside}"')
    for statement in others:
        connection.execute(statement)
    changed = [table for table in before if _signature(connection, table) != before[table]]
    if changed:
        raise DomainError("unsupported_schema", "The rebuilt tables do not hold the rows they held before; no changes made",
                          details={"tables": changed})


def _keys_off(connection):
    # SQLite ignores foreign_keys inside a transaction, and a rename must not rewrite references.
    connection.execute("PRAGMA foreign_keys = OFF")
    connection.execute("PRAGMA legacy_alter_table = ON")


def _keys_on(connection):
    connection.execute("PRAGMA legacy_alter_table = OFF")
    connection.execute("PRAGMA foreign_keys = ON")


def adopt(paths, found, attempt, row, rewrite, adopted):
    """``adopted`` is the path of a store already at the target, which is only opened: no lock, no copy, no write.

    Otherwise ``rewrite(connection)`` runs in the migration's transaction and the record gets ``row``."""
    body = migration._plan_body(paths, found)
    validated = {**body, "plan_digest": canonical_hash(body)}

    def readback(source):
        return host_assembly(ChangeFeed(), found.extensions, tables=record.recorded(source))

    def inside(connection):
        if record.RECORD_TABLE not in table_names(connection):
            connection.execute(record.RECORD_DDL)
        rewrite(connection)
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise DomainError("unsupported_schema", "The rebuilt tables contain invalid references; no changes made")
        connection.execute(
            f"INSERT INTO {record.RECORD_TABLE} (id, version, contribution) VALUES (:id, :version, :contribution) "
            "ON CONFLICT(id) DO UPDATE SET version = excluded.version, contribution = excluded.contribution", row)

    if adopted is not None:
        Database(adopted, assembly=readback(adopted)).open_existing().close()
        return migration._report(paths, found, validated, applied=False, already_migrated=True, backup=None)
    return migration._apply_transition(paths, found, validated, backup=making.copy_for(paths, attempt), inside=inside,
                                       readback=readback, before_transaction=_keys_off, after_transaction=_keys_on)
