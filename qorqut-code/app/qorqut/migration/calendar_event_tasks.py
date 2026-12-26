from qorqut.composition.calendar_event_tasks import OWNER, SCHEMA
from qorqut.migration._steps import keys, adding

NAME = 'calendar_event_tasks'
OBJECTS = frozenset(keys(SCHEMA))
strip, forward, backward, held_rows = adding(OWNER, keys(SCHEMA))
