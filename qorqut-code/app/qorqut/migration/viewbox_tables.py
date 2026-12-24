"""Remove the exported link-board tables; reverting recreates them empty."""
from dataclasses import replace

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from qorqut.migration import removal

NAME = 'viewbox_tables'
TABLES = ('agent_viewbox_boards', 'agent_viewbox_items')
DEFINITIONS = (
    """CREATE TABLE agent_viewbox_boards (
    agent_id TEXT PRIMARY KEY REFERENCES principals(id),
    sequence INTEGER NOT NULL DEFAULT 0 CHECK (sequence >= 0),
    updated_at TEXT NOT NULL
)""",
    """CREATE TABLE agent_viewbox_items (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES principals(id),
    canonical_link TEXT NOT NULL CHECK (length(canonical_link) BETWEEN 1 AND 4096),
    link TEXT NOT NULL CHECK (length(link) BETWEEN 1 AND 4096),
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 80),
    created_at TEXT NOT NULL,
    placed_at TEXT NOT NULL,
    placement_sequence INTEGER NOT NULL CHECK (placement_sequence >= 1),
    UNIQUE (agent_id, canonical_link),
    UNIQUE (agent_id, placement_sequence)
)""",
)
OBJECTS = frozenset()
REMOVES = frozenset(('table', table) for table in TABLES)


def strip(contribution):
    """Reconstruct the focus contribution as it stood before the removal."""
    if type(contribution) is not StorageContribution or contribution.owner != 'focus':
        return contribution
    schema = list(contribution.schema)
    marker = next(index for index, sql in enumerate(schema)
                  if sql.startswith("INSERT INTO change_sequences(name, value) VALUES ('focus_board'"))
    schema[marker:marker] = DEFINITIONS
    tables = dict(contribution.tables)
    tables['agent_viewbox_boards'] = TableSpec(('agent_id',), revision_column=None)
    tables['agent_viewbox_items'] = TableSpec(('id',), revision_column=None)
    return replace(contribution, tables=tables, schema=tuple(schema))


def forward(connection, objects):
    removal.drop(connection, REMOVES)


def backward(connection):
    removal.recreate(connection, DEFINITIONS)


def held_rows(connection):
    return 0
