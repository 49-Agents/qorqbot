from qorqut_operations.contracts import DomainError
from qorqut.migration._steps import create, swapped

NAME = 'context_step_aside'
NEW_INDEX = 'context_inputs_single_processing'
OLD_INDEX = 'context_inputs_single_open_head'
OBJECTS = frozenset({('index', NEW_INDEX)})
CHANGED = frozenset({('index', OLD_INDEX)})
_OPEN = "state IN ('processing','blocked','discard_requested')"
_INDEX = 'CREATE UNIQUE INDEX {} ON context_inputs((1))\n    WHERE {}'
_CURRENT = _INDEX.format(NEW_INDEX, "state = 'processing'")
_EARLIER = _INDEX.format(OLD_INDEX, _OPEN)


def strip(contribution):
    return swapped(contribution, 'context-queue', {_CURRENT: (_EARLIER,)},
                   'The Context queue schema does not carry the single processing index')


def forward(connection, objects):
    connection.execute(f'DROP INDEX {OLD_INDEX}')
    create(connection, objects, [('index', NEW_INDEX)])


def backward(connection):
    if held_rows(connection):
        raise DomainError('validation_error', 'More than one Context input is open (processing, blocked or discard requested); '
                          'the earlier index cannot hold. Retry or discard them first. No changes made')
    connection.execute(f'DROP INDEX {NEW_INDEX}')
    connection.execute(_EARLIER)


def held_rows(connection):
    """The open inputs beyond the one that the earlier index allows."""
    return max(0, connection.execute(f'SELECT count(*) FROM context_inputs WHERE {_OPEN}').fetchone()[0] - 1)
