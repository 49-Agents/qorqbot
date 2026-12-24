"""Add canonical owner input and resumable intake; never backfill/replay history."""
from dataclasses import replace
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.signoffs.submissions import SCHEMA, TABLES

NAME = 'signoff_submissions'
_ORDER = (('table','signoff_submissions'), ('trigger','signoff_submissions_no_update'),
          ('trigger','signoff_submissions_no_delete'), ('table','signoff_submission_state'),
          ('index','signoff_submission_pending'))
OBJECTS = frozenset(_ORDER)


def strip(contribution):
    if type(contribution) is StorageContribution and contribution.owner == 'signoffs':
        return replace(contribution, tables={k:v for k,v in contribution.tables.items() if k not in TABLES},
                       schema=tuple(ddl for ddl in contribution.schema if ddl not in SCHEMA))
    return contribution


def forward(connection, objects):
    for key in _ORDER:
        connection.execute(objects[key][1])


def backward(connection):
    if held_rows(connection):
        raise DomainError('validation_error', 'Canonical submissions are referenced by retained decisions, receipts and inbox events; a populated intake store cannot be downgraded')
    connection.execute('DROP TABLE signoff_submission_state')
    connection.execute('DROP TABLE signoff_submissions')


def held_rows(connection):
    return connection.execute('SELECT count(*) FROM signoff_submissions').fetchone()[0]
