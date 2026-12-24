"""Index the Task comments that carry references, for the Signoff recipient lookup at event finalization.

A Signoff response notifies the current assignees of every Task whose note cites that Signoff in the Signoff's review
scope. The lookup searched every assigned Task and read its whole discussion once per change, and a unit revisits each
pending owner submission as well as its own changes. The partial index holds only the Task comments that carry a
reference (a small part of the discussion) and the lookup is now one statement for all the Signoffs of a unit.

This transform is a step of the ordered upgrade and has no command of its own:

    python -m qorqut.migration.upgrade inspect|apply|revert --instance-root ROOT

It creates ``thread_messages_task_refs``; no row changes. Reverting drops it.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.discussion import schema as discussion
from qorqut_operations.storage.assembly import StorageContribution

NAME = 'signoff_recipients'
INDEX = discussion.THREAD_REFS_INDEX
DDL = next(sql for sql in discussion.THREAD_SCHEMA if f'INDEX {INDEX} ' in sql)
OBJECTS = frozenset({('index', INDEX)})


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution or contribution.owner != 'discussion':
        return contribution
    if contribution.schema.count(DDL) != 1:
        raise DomainError('invalid_database', 'The discussion schema does not carry the Signoff recipient index')
    return replace(contribution, schema=tuple(sql for sql in contribution.schema if sql != DDL))


def forward(connection, objects):
    """Create the compiled index. The caller owns the transaction."""
    connection.execute(objects[('index', INDEX)][1])


def backward(connection):
    """The inverse of ``forward``; the index holds no rows of its own."""
    connection.execute(f'DROP INDEX "{INDEX}"')


def held_rows(connection):
    """An index holds no rows, so reverting it never withholds anything."""
    return 0