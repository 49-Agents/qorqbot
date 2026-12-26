from dataclasses import replace

from qorqut.experience.schema import (CLASSES, CLASSES_STATEMENTS, KIND_CLASSES, OBSERVATION_COLUMNS, OBSERVATIONS,
                                      OBSERVATIONS_TAIL, OWNER, SEED_CLASSES, SEED_ROWS)
from qorqut.migration import _steps

NAME = 'observation_classes'
_INDEX = 'experience_observations_class'
_ORDER = (('table', CLASSES), ('index', 'experience_classes_label'))
OBJECTS = frozenset((*_ORDER, ('index', _INDEX)))
CHANGED = frozenset({('table', OBSERVATIONS)})


def _earlier(definition):
    return _steps.reended(definition, OBSERVATIONS_TAIL + '\n)', '\n)',
                           'The observations table does not carry the class and the events', OBSERVATION_COLUMNS[0])


def strip(contribution):
    if not _steps.owned(contribution, OWNER):
        return contribution
    return _steps.with_earlier(
        replace(contribution, tables={name: spec for name, spec in contribution.tables.items() if name != CLASSES},
                schema=tuple(sql for sql in contribution.schema if sql not in CLASSES_STATEMENTS)),
        OWNER, OBSERVATIONS, _earlier)


def forward(connection, objects):
    _steps.create(connection, objects, _ORDER)
    for statement in SEED_ROWS:
        connection.execute(statement)
    _steps.add_columns(connection, OBSERVATIONS, OBSERVATION_COLUMNS)
    for kind, slug in KIND_CLASSES.items():
        connection.execute(f'UPDATE {OBSERVATIONS} SET class_id=(SELECT id FROM {CLASSES} WHERE slug=?) WHERE kind=?', (slug, kind))
    _steps.store(connection, OBSERVATIONS, objects[('table', OBSERVATIONS)][1], 'observations')
    _steps.create(connection, objects, [('index', _INDEX)])


def backward(connection):
    earlier = _earlier(_steps.stored(connection, OBSERVATIONS))
    connection.execute(f'DROP INDEX {_INDEX}')
    _steps.drop_columns(connection, OBSERVATIONS, OBSERVATION_COLUMNS, earlier, 'observations')
    _steps.drop(connection, [('table', CLASSES)])


def held_rows(connection):
    """What ``forward`` would not make again: added classes, and observations with events or a class their kind does not give."""
    seeded = [slug for slug, _, _ in SEED_CLASSES]
    given = ' '.join(f"WHEN '{kind}' THEN '{slug}'" for kind, slug in KIND_CLASSES.items())
    added = connection.execute(f"SELECT count(*) FROM {CLASSES} WHERE id NOT IN ({', '.join('?' * len(seeded))})", seeded).fetchone()[0]
    return added + connection.execute(
        f"SELECT count(*) FROM {OBSERVATIONS} WHERE json_array_length(events_json)>0 OR coalesce(class_id,'')<>"
        f"coalesce(CASE kind {given} END,'')").fetchone()[0]
