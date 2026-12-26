from qorqut.composition.extension_deliveries import OWNER, SCHEMA
from qorqut.migration._steps import keys, adding

NAME = 'extension_deliveries'
OBJECTS = frozenset(keys(SCHEMA))
strip, forward, backward, held_rows = adding(OWNER, keys(SCHEMA))
