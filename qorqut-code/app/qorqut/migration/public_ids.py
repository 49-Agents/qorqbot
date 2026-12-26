from qorqut_operations.tasks.schema import TASK_ID_NOCASE_INDEX, TASK_MOVE_ID_NOCASE_INDEX
from qorqut.composition.public_ids import OWNER, SCHEMA
from qorqut.migration._steps import create, drop, keys, adding, without

NAME = 'public_ids'
_TASK_INDEXES = (('index', TASK_ID_NOCASE_INDEX), ('index', TASK_MOVE_ID_NOCASE_INDEX))
OBJECTS = frozenset((*keys(SCHEMA), *_TASK_INDEXES))
_strip, _create, _drop_tables, held_rows = adding(OWNER, keys(SCHEMA))


def strip(contribution):
    return without(_strip(contribution), 'tasks', _TASK_INDEXES)


def forward(connection, objects):
    _create(connection, objects)
    create(connection, objects, _TASK_INDEXES)


def backward(connection):
    drop(connection, _TASK_INDEXES)
    _drop_tables(connection)
