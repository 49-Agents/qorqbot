from qorqut_operations.contracts import DomainError
from qorqut.experience.schema import OWNER, PROPOSALS
from qorqut.migration._steps import widening

NAME = 'delta_proposal_targets'
OBJECTS = frozenset()
CHANGED = frozenset({('table', PROPOSALS)})
# The check of the name reads the kind, so the name comes second and is dropped first.
_COLUMNS = ("target_kind TEXT CHECK(target_kind IS NULL OR target_kind IN ('core','plugin','extension'))",
            "target_name TEXT CHECK(CASE WHEN target_name IS NULL THEN coalesce(target_kind,'core')='core' ELSE "
            "length(target_name) BETWEEN 1 AND 100 AND coalesce(target_kind IN ('plugin','extension'),0) END)")
_ANCHOR = ' updated_at TEXT NOT NULL,\n'
_CURRENT = _ANCHOR + ''.join(f' {column},\n' for column in _COLUMNS)


def _earlier(definition):
    if definition.count(_CURRENT) != 1:
        raise DomainError('invalid_database', 'The delta proposals table does not carry the proposal target')
    return definition.replace(_CURRENT, _ANCHOR)


strip, forward, backward, held_rows = widening(OWNER, PROPOSALS, _COLUMNS, 'delta proposals', lambda sql: _earlier(sql))
