from qorqut_operations.storage.assembly import CORE_OWNER
from qorqut.migration._steps import reended, widening

NAME = 'project_hierarchy'
TABLE = 'projects'
OBJECTS = frozenset()
CHANGED = frozenset({('table', TABLE)})
_COLUMNS = ('parent_id TEXT', 'archived_with TEXT', 'folder TEXT')
_END = ', archived_at TEXT, archived_by TEXT REFERENCES principals(id)'


def _earlier(definition):
    return reended(definition, f'{_END}, {", ".join(_COLUMNS)})', f'{_END})',
                   'The projects table does not carry the project hierarchy')


strip, forward, backward, held_rows = widening(CORE_OWNER, TABLE, _COLUMNS, 'projects', lambda sql: _earlier(sql))
