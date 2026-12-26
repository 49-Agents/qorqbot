from qorqut_operations.contracts import DomainError
from qorqut_operations.signoffs.submissions import SCHEMA
from qorqut.migration._steps import adding, keys

NAME = 'signoff_submissions'
_ORDER = keys(SCHEMA)
OBJECTS = frozenset(_ORDER)
strip, forward, _, held_rows = adding('signoffs', _ORDER, whole=False, held='signoff_submissions')


def backward(connection):
    if held_rows(connection):
        raise DomainError('validation_error', 'Canonical submissions are referenced by retained decisions, receipts and inbox '
                          'events; a populated intake store cannot be downgraded')
    for table in ('signoff_submission_state', 'signoff_submissions'):
        connection.execute(f'DROP TABLE {table}')
