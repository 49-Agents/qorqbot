from qorqut.experience.schema import FLARES, FLARE_STATEMENTS, OWNER
from qorqut.migration._steps import adding, keys

NAME = 'flares'
_ORDER = keys(FLARE_STATEMENTS)
OBJECTS = frozenset(_ORDER)
strip, forward, backward, held_rows = adding(OWNER, _ORDER, whole=False, held=FLARES)
