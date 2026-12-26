from qorqut_operations.storage.specs import TableSpec
from qorqut.migration import removal
from qorqut.migration._steps import keys, owned, with_inserted

NAME = 'viewbox_tables'
_DEFINITIONS = (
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
REMOVES = frozenset(keys(_DEFINITIONS))


def strip(contribution):
    if not owned(contribution, 'focus'):
        return contribution
    return with_inserted(contribution, "INSERT INTO change_sequences(name, value) VALUES ('focus_board'", _DEFINITIONS,
                         {'agent_viewbox_boards': TableSpec(('agent_id',), revision_column=None),
                          'agent_viewbox_items': TableSpec(('id',), revision_column=None)})


def forward(connection, objects):
    removal.drop(connection, REMOVES)


def backward(connection):
    removal.recreate(connection, _DEFINITIONS)


def held_rows(connection):
    return 0
