"""Add the private conversation inbox delivery record."""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut.composition.inbox_deliveries import OWNER, TABLE

NAME = 'inbox_deliveries'
OBJECTS = frozenset({('table', TABLE)})


def strip(contribution):
    return None if type(contribution) is StorageContribution and contribution.owner == OWNER else contribution


def forward(connection, objects):
    connection.execute(objects[('table', TABLE)][1])


def backward(connection):
    connection.execute(f'DROP TABLE "{TABLE}"')


def held_rows(connection):
    return connection.execute(f'SELECT count(*) FROM "{TABLE}"').fetchone()[0]
