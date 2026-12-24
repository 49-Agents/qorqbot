"""Add the flare queue and its item and observation links."""
from dataclasses import replace

from qorqut_operations.storage.assembly import StorageContribution
from qorqut.experience.schema import OWNER, FLARES, FLARE_ITEMS, FLARE_OBSERVATIONS, FLARE_STATEMENTS

NAME = 'flares'
OBJECTS = frozenset({('table', FLARES), ('table', FLARE_ITEMS), ('table', FLARE_OBSERVATIONS),
                     ('index', 'flares_state_raised')})
_ORDER = (('table', FLARES), ('index', 'flares_state_raised'), ('table', FLARE_ITEMS), ('table', FLARE_OBSERVATIONS))


def strip(contribution):
    if type(contribution) is not StorageContribution or contribution.owner != OWNER:
        return contribution
    return replace(contribution, tables={k: v for k, v in contribution.tables.items()
                                         if k not in (FLARES, FLARE_ITEMS, FLARE_OBSERVATIONS)},
                   schema=tuple(sql for sql in contribution.schema if sql not in FLARE_STATEMENTS))


def forward(connection, objects):
    for key in _ORDER:
        connection.execute(objects[key][1])


def backward(connection):
    for table in (FLARE_OBSERVATIONS, FLARE_ITEMS, FLARES):
        connection.execute(f'DROP TABLE "{table}"')


def held_rows(connection):
    return connection.execute(f'SELECT count(*) FROM {FLARES}').fetchone()[0]
