"""Empty additive authority ledger. No old approval is upgraded into new authority."""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.contracts import DomainError
from qorqut_operations.authority.schema import OWNER, TABLES

NAME = 'ordubashy_authority'
OBJECTS = frozenset(('table', name) for name in TABLES)


def strip(contribution):
    return None if type(contribution) is StorageContribution and contribution.owner == OWNER else contribution


def forward(connection, objects):
    for name in TABLES:
        connection.execute(objects[('table', name)][1])


def backward(connection):
    if held_rows(connection):
        raise DomainError('authority_held', 'Authority history cannot be discarded into permissive rollback; retain the gate and quarantine work')
    for name in reversed(TABLES):
        connection.execute(f'DROP TABLE "{name}"')


def held_rows(connection):
    return sum(connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in TABLES)
