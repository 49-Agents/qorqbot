from functools import partial

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec


def store(owner, table, keys, schema, *, mutable=True, revision_column=None):
    """The ``storage_contribution`` callable of an owner with one table."""
    return partial(StorageContribution, owner, {table: TableSpec(keys, None, mutable, revision_column)}, schema=schema)


# The SQL these helpers give is part of the digest of existing stores, white space included.
def statements(text):
    """Splits SQL at its blank lines, one statement each."""
    return tuple(text.strip().split("\n\n"))


def changed(columns):
    return " OR ".join(f"NEW.{column} IS NOT OLD.{column}" for column in columns.split())


def guard(name, event, table, message, when=""):
    """A trigger that aborts ``event`` with ``message``; ``when`` is a ``WHEN`` clause with its line end."""
    return f"CREATE TRIGGER {name} BEFORE {event} ON {table}\n{when}BEGIN\n    SELECT RAISE(ABORT, '{message}');\nEND"


def append_only(table, message):
    return tuple(f"CREATE TRIGGER {table}_no_{event.lower()} BEFORE {event} ON {table} "
                 f"BEGIN SELECT RAISE(ABORT,'{message}'); END" for event in ("UPDATE", "DELETE"))
