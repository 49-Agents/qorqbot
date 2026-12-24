"""Add the host-only calendar event to Task links."""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut.composition.calendar_event_tasks import OWNER, TABLE

NAME = 'calendar_event_tasks'
OBJECTS = frozenset({('table', TABLE)})


def strip(contribution):
    if type(contribution) is StorageContribution and contribution.owner == OWNER:
        return None
    return contribution


def forward(connection, objects):
    connection.execute(objects[('table', TABLE)][1])


def backward(connection):
    connection.execute(f'DROP TABLE "{TABLE}"')


def held_rows(connection):
    return connection.execute(f'SELECT count(*) FROM "{TABLE}"').fetchone()[0]
