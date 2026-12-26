from qorqut.composition.installed_extensions import OWNER, SCHEMA
from qorqut.migration._steps import keys, adding

NAME = 'installed_extensions'
OBJECTS = frozenset(keys(SCHEMA))
strip, forward, backward, held_rows = adding(OWNER, keys(SCHEMA))
