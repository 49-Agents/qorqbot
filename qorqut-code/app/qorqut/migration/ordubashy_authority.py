from qorqut_operations.authority.schema import OWNER, SCHEMA
from qorqut_operations.contracts import DomainError
from qorqut.migration._steps import keys, adding

NAME = 'ordubashy_authority'
OBJECTS = frozenset(keys(SCHEMA))
strip, forward, _drop_tables, held_rows = adding(OWNER, keys(SCHEMA))


def backward(connection):
    if held_rows(connection):
        raise DomainError('authority_held', 'Authority history cannot be discarded into permissive rollback; '
                                            'retain the gate and quarantine work')
    _drop_tables(connection)
