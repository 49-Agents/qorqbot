from dataclasses import replace

from qorqut_operations.storage.specs import TableSpec
from qorqut.experience.schema import OBSERVATIONS, OWNER
from qorqut.migration._steps import owned, reended, widening

NAME = 'rule_checks'
OBJECTS = frozenset()
CHANGED = frozenset({('table', OBSERVATIONS)})
_COLUMNS = ("owner_check TEXT CHECK(owner_check IS NULL OR owner_check IN ('unchecked','approved','rejected'))",
            'check_signoff_id TEXT', 'checked_at TEXT')
_END = ' created_at TEXT NOT NULL'


def _earlier(definition):
    return reended(definition, ',\n '.join((_END, *_COLUMNS)) + '\n)', _END + '\n)',
                   "The observations table does not carry the owner's rule check")


_strip, forward, backward, held_rows = widening(OWNER, OBSERVATIONS, _COLUMNS, 'observations', lambda sql: _earlier(sql))


def strip(contribution):
    if not owned(contribution, OWNER):
        return contribution
    # Before this step the rows of the table were append-only.
    plain = TableSpec(('id',), mutable=False, revision_column=None)
    return replace(_strip(contribution), tables={**contribution.tables, OBSERVATIONS: plain})
