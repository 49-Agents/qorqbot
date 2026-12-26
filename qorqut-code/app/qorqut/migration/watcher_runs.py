from qorqut.watcher.schema import OWNER, SCHEMA
from qorqut.migration._steps import keys, adding

NAME = 'watcher_runs'
OBJECTS = frozenset(keys(SCHEMA))
strip, forward, backward, held_rows = adding(OWNER, keys(SCHEMA), held='"watcher_runs"')
