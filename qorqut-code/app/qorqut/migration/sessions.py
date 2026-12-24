"""Offline, reversible addition of sessions and their updates."""

from qorqut_operations.storage.assembly import StorageContribution

from qorqut.sessions.schema import INDEXES, OWNER, SESSIONS, UPDATES

NAME = 'sessions'
OBJECTS = frozenset({('table', SESSIONS), ('table', UPDATES), *(('index', name) for name in INDEXES)})
_ORDER = (('table', SESSIONS), ('index', 'sessions_state_created'), ('table', UPDATES),
          ('index', 'session_updates_session_created'), ('index', 'session_updates_unread'))


def strip(contribution):
    if type(contribution) is StorageContribution and contribution.owner == OWNER:
        return None
    return contribution


def forward(connection, objects):
    for key in _ORDER:
        connection.execute(objects[key][1])


def backward(connection):
    connection.execute(f'DROP TABLE "{UPDATES}"')
    connection.execute(f'DROP TABLE "{SESSIONS}"')


def held_rows(connection):
    return sum(connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] for table in (SESSIONS, UPDATES))
