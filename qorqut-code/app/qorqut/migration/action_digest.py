from qorqut_context.integration.action_digest.schema import OWNER, SCHEMA
from qorqut.migration._steps import drop, keys, adding

NAME = 'action_digest'
OBJECTS = frozenset(keys(SCHEMA))
strip, forward, _drop_tables, held_rows = adding(OWNER, keys(SCHEMA))


def backward(connection):
    drop(connection, [('trigger', 'context_action_digest_inputs')])
    _drop_tables(connection)
