from qorqut_operations.discussion.schema import THREAD_REFS_INDEX, THREAD_SCHEMA
from qorqut.migration._steps import create, drop, key, swapped

NAME = 'signoff_recipients'
_INDEX = ('index', THREAD_REFS_INDEX)
_DDL = next(sql for sql in THREAD_SCHEMA if key(sql) == _INDEX)
OBJECTS = frozenset({_INDEX})


def strip(contribution):
    return swapped(contribution, 'discussion', {_DDL: ()}, 'The discussion schema does not carry the Signoff recipient index')


def forward(connection, objects):
    create(connection, objects, [_INDEX])


def backward(connection):
    drop(connection, [_INDEX])


def held_rows(connection):
    return 0
