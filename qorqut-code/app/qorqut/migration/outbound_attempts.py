from qorqut.composition.outbound_attempts import OWNER, SCHEMA
from qorqut.migration._steps import keys, adding

NAME = 'outbound_attempts'
OBJECTS = frozenset(keys(SCHEMA))
strip, forward, backward, held_rows = adding(OWNER, keys(SCHEMA))
