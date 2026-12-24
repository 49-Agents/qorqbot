"""Add the durable queue for owner Chat inputs held during a compaction handoff."""
from dataclasses import replace

from qorqut_operations.storage.assembly import StorageContribution

from qorqut.native_chat.schema import OWNER

NAME = "native_chat_held_inputs"
TABLE = "native_held_inputs"
INDEXES = ("native_held_inputs_queue", "native_held_inputs_compaction")
TRIGGERS = ("native_held_inputs_guard", "native_held_inputs_no_delete")
_ORDER = (("table", TABLE), *(('index', name) for name in INDEXES), *(('trigger', name) for name in TRIGGERS))
OBJECTS = frozenset(_ORDER)


def _belongs(sql: str) -> bool:
    text = sql.lstrip()
    return (text.startswith(f"CREATE TABLE {TABLE} (")
            or any(text.startswith(f"CREATE INDEX {name} ON ") for name in INDEXES)
            or any(text.startswith(f"CREATE TRIGGER {name} ") for name in TRIGGERS))


def strip(contribution):
    """Return the native Chat contribution before the held-input table was added."""
    if type(contribution) is not StorageContribution or contribution.owner != OWNER:
        return contribution
    return replace(contribution,
                   tables={name: spec for name, spec in contribution.tables.items() if name != TABLE},
                   immutable_fields={name: fields for name, fields in contribution.immutable_fields.items() if name != TABLE},
                   schema=tuple(sql for sql in contribution.schema if not _belongs(sql)))


def forward(connection, objects) -> None:
    for key in _ORDER:
        connection.execute(objects[key][1])


def backward(connection) -> None:
    for name in reversed(TRIGGERS):
        connection.execute(f'DROP TRIGGER "{name}"')
    for name in reversed(INDEXES):
        connection.execute(f'DROP INDEX "{name}"')
    connection.execute(f'DROP TABLE "{TABLE}"')


def held_rows(connection) -> int:
    count = connection.execute(f'SELECT count(*) FROM "{TABLE}"').fetchone()[0]
    return count
