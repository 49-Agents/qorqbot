from qorqut.composition.inbox_deliveries import OWNER, SCHEMA
from qorqut.migration._steps import keys, adding

NAME = 'inbox_deliveries'
OBJECTS = frozenset(keys(SCHEMA))
strip, forward, backward, held_rows = adding(OWNER, keys(SCHEMA))
