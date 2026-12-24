"""Let a stated reason reopen a verified outcome, and with it its closed Task.

Two guards of the acceptance ledger change; no row does. A settled outcome could leave that state on the owner's decision
alone. Now one that an agent verified also reopens on a new ``unverified`` record, which names why the result is wrong; one
the owner confirmed or waived still needs the owner. A closed Task reopens once an outcome below it is open again.

Reverting restores the two earlier guards. Outcomes reopened since stay open and valid under them.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.tasks.outcome_schema import SCHEMA

NAME = 'outcome_reopening'
OBJECTS = frozenset()
EARLIER = {
    'task_outcomes_reopen': """CREATE TRIGGER task_outcomes_reopen BEFORE UPDATE OF state ON task_outcomes
    WHEN OLD.state IN ('satisfied','waived') AND NEW.state IS NOT OLD.state AND NOT EXISTS (
      SELECT 1 FROM task_outcome_evidence e WHERE e.id=NEW.evidence_id AND e.outcome_id=OLD.id
        AND e.outcome_revision=OLD.revision AND e.evidence_key=OLD.evidence_key AND e.label='owner_reopened')
    BEGIN SELECT RAISE(ABORT,'Settled outcomes require new authenticated owner direction to reopen'); END""",
    'tasks_settled_outcomes_reopen': """CREATE TRIGGER tasks_settled_outcomes_reopen BEFORE UPDATE OF status ON tasks
    WHEN OLD.status IN ('done','cancelled') AND NEW.status NOT IN ('done','cancelled')
      AND EXISTS (WITH RECURSIVE descendants(id) AS (
    SELECT OLD.id UNION SELECT t.id FROM tasks t JOIN descendants d ON t.parent_id=d.id)
    SELECT count(*) FROM task_outcomes o JOIN descendants d ON o.task_id=d.id
    LEFT JOIN task_outcome_evidence e ON e.id=o.evidence_id
    HAVING count(*)>0 AND max(CASE WHEN o.state='open' AND e.label='owner_reopened'
      AND e.outcome_id=o.id AND e.evidence_key=o.evidence_key AND e.outcome_revision=o.revision-1
      THEN 1 ELSE 0 END)=0)
    BEGIN SELECT RAISE(ABORT,'Reopen a named outcome with new owner direction, not a stale Task summary'); END""",
}
CHANGED = frozenset(('trigger', name) for name in EARLIER)
_CURRENT = {next(sql for sql in SCHEMA if sql.startswith(f'CREATE TRIGGER {name} ')): earlier for name, earlier in EARLIER.items()}


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution or contribution.owner != 'tasks':
        return contribution
    if not set(_CURRENT) <= set(contribution.schema):
        raise DomainError('invalid_database', 'The Task schema does not carry the reopening guards')
    return replace(contribution, schema=tuple(_CURRENT.get(sql, sql) for sql in contribution.schema))


def _replace(connection, definitions):
    for name, definition in definitions.items():
        connection.execute(f'DROP TRIGGER "{name}"')
        connection.execute(definition)


def forward(connection, objects):
    """Put the compiled guards in place of the earlier ones. The caller owns the transaction."""
    _replace(connection, {name: objects[('trigger', name)][1] for name in EARLIER})


def backward(connection):
    _replace(connection, EARLIER)


def held_rows(connection):
    """No row depends on the changed guards."""
    return 0
