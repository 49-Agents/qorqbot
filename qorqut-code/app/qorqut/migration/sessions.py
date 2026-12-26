from qorqut.sessions.schema import OWNER, SCHEMA
from qorqut.migration._steps import keys, adding

NAME = 'sessions'
OBJECTS = frozenset(keys(SCHEMA))
strip, forward, backward, held_rows = adding(OWNER, keys(SCHEMA))
