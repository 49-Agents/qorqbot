from qorqut.migration._steps import count, keys, adding
from qorqut.workflow_runs.schema import OWNER, RUNS, SCHEMA

NAME = 'workflow_runs'
SCHEDULES = 'workflow_schedules'
_ORDER = (*keys(SCHEMA), ('table', SCHEDULES), ('index', 'workflow_schedules_agent'))
OBJECTS = frozenset(_ORDER)
strip, forward, backward, _ = adding(OWNER, _ORDER)


def held_rows(connection):
    # The later step ``schedules`` takes the schedules table out.
    present = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return count(connection, [table for table in (RUNS, SCHEDULES) if table in present])
