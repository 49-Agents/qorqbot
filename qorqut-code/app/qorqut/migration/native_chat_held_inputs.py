from qorqut.migration._steps import count, create, drop, keys, without
from qorqut.native_chat.schema import OWNER, SCHEMA

NAME = 'native_chat_held_inputs'
_ORDER = tuple(item for item in keys(SCHEMA) if item[1].startswith('native_held_inputs'))
OBJECTS = frozenset(_ORDER)


def strip(contribution):
    return without(contribution, OWNER, _ORDER)


def forward(connection, objects) -> None:
    create(connection, objects, _ORDER)


def backward(connection) -> None:
    drop(connection, _ORDER[::-1])


def held_rows(connection) -> int:
    return count(connection, ['native_held_inputs'])
