"""Offline, reversible addition of the public act a session was given, with the approval it stands on."""

from qorqut.sessions.public_acts import OWNER, TABLE

NAME = 'public_acts'
OBJECTS = frozenset({('table', TABLE)})


def strip(contribution):
    return None if contribution.owner == OWNER else contribution


def forward(connection, objects):
    connection.execute(objects[('table', TABLE)][1])


def backward(connection):
    connection.execute(f'DROP TABLE "{TABLE}"')


def held_rows(connection):
    return connection.execute(f'SELECT count(*) FROM "{TABLE}"').fetchone()[0]
