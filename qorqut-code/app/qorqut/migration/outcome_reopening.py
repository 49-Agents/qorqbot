from qorqut_operations.tasks.outcome_schema import SCHEMA
from qorqut.migration._steps import key, swapped

NAME = 'outcome_reopening'
OBJECTS = frozenset()
_EARLIER = {('trigger', sql.split()[2]): sql for sql in (
    """CREATE TRIGGER task_outcomes_reopen BEFORE UPDATE OF state ON task_outcomes
    WHEN OLD.state IN ('satisfied','waived') AND NEW.state IS NOT OLD.state AND NOT EXISTS (
      SELECT 1 FROM task_outcome_evidence e WHERE e.id=NEW.evidence_id AND e.outcome_id=OLD.id
        AND e.outcome_revision=OLD.revision AND e.evidence_key=OLD.evidence_key AND e.label='owner_reopened')
    BEGIN SELECT RAISE(ABORT,'Settled outcomes require new authenticated owner direction to reopen'); END""",
    """CREATE TRIGGER tasks_settled_outcomes_reopen BEFORE UPDATE OF status ON tasks
    WHEN OLD.status IN ('done','cancelled') AND NEW.status NOT IN ('done','cancelled')
      AND EXISTS (WITH RECURSIVE descendants(id) AS (
    SELECT OLD.id UNION SELECT t.id FROM tasks t JOIN descendants d ON t.parent_id=d.id)
    SELECT count(*) FROM task_outcomes o JOIN descendants d ON o.task_id=d.id
    LEFT JOIN task_outcome_evidence e ON e.id=o.evidence_id
    HAVING count(*)>0 AND max(CASE WHEN o.state='open' AND e.label='owner_reopened'
      AND e.outcome_id=o.id AND e.evidence_key=o.evidence_key AND e.outcome_revision=o.revision-1
      THEN 1 ELSE 0 END)=0)
    BEGIN SELECT RAISE(ABORT,'Reopen a named outcome with new owner direction, not a stale Task summary'); END""")}
CHANGED = frozenset(_EARLIER)


def strip(contribution):
    return swapped(contribution, 'tasks', {sql: (_EARLIER[key(sql)],) for sql in SCHEMA if key(sql) in _EARLIER},
                   'The Task schema does not carry the reopening guards')


def _replace(connection, definitions):
    for item in _EARLIER:
        connection.execute(f'DROP TRIGGER "{item[1]}"')
        connection.execute(definitions[item])


def forward(connection, objects):
    _replace(connection, {item: objects[item][1] for item in _EARLIER})


def backward(connection):
    _replace(connection, _EARLIER)


def held_rows(connection):
    return 0
