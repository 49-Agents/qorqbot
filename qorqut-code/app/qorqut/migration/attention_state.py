from qorqut.composition.attention import ATTENTION_COLUMNS, ATTENTION_TAIL
from qorqut.migration._steps import reended, widening

NAME = 'attention_state'
TABLE = 'agent_attention'
OBJECTS = frozenset()
CHANGED = frozenset({('table', TABLE)})


def _earlier(definition):
    return reended(definition, ATTENTION_TAIL + '\n    )', '\n    )',
                   'The attention table does not carry the focus revision and reminded key', ATTENTION_COLUMNS[0])


strip, forward, backward, _ = widening('ordubashy-attention', TABLE, ATTENTION_COLUMNS, 'attention', _earlier)


def held_rows(connection):
    return connection.execute(f'SELECT count(*) FROM {TABLE} WHERE focus_revision<>0 OR board_reminded_key IS NOT NULL').fetchone()[0]
