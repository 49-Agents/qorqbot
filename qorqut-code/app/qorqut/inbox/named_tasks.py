"""The current state of the Tasks that an event or message names, shown beside its text.

A text names a Task by its public id, or, as old messages do, by a stored id that is a UUID or five characters.

An old instruction is then checked against today's records and not against what the text says about them. This only reads:
nothing is refused or run because of what a Task's state is. A Task the reader may not read, and an id that names no Task,
are left out without a hint."""
import re

from qorqut.composition import public_ids as public_names
from qorqut_operations.records import public_ids
from qorqut_operations.records.locate import ScopeReach
from qorqut_operations.tasks.lifecycle import closed_at
from qorqut_operations.tasks.scope import task_context
from qorqut_operations.tasks.workers import People, project_workers

SHOWN = 5
# The most distinct id-shaped words of one text that are looked up, all forms together. Ordinary five- and six-letter words
# are id-shaped too, so this is more than the longest message holds.
TEXT_CANDIDATES = 4000
CHUNK = 500
# A whole word that has the form of a UUID, or five or six characters of the public alphabet in either case. A part of a
# longer word, of a UUID or of words joined by '-' is not one.
LETTERS = public_ids.ALPHABET + public_ids.ALPHABET.upper()
WORD = re.compile(rf'(?<![\w-])(?:(?i:{public_ids.INTERNAL_UUID.pattern})|[{LETTERS}]{{5,{public_ids.LENGTH}}})(?![\w-])')


def named_tasks(app, ctx, uow, *, refs=(), text=''):
    """``{"tasks": [...], "tasks_total": N}`` for the Tasks named by ``refs`` and by ids written in ``text``.

    ``refs`` are ``{"type": "task", "id", "project_id"}`` and come first; other types are ignored. A Task is found by its
    id and read where it is now, so ``project_id`` is not trusted. ``tasks`` holds at most ``SHOWN`` entries and
    ``tasks_total`` counts every named Task the reader may read. ``{}`` when there is none."""
    return named_tasks_each(app, ctx, uow, [(refs, text)])[0]


def named_tasks_each(app, ctx, uow, mentions):
    """``named_tasks`` for each ``(refs, text)`` of a page, from one lookup for all of them."""
    named = [_named(refs, text) for refs, text in mentions]
    tasks = _find(uow.connection, [value for found in named for value in found])
    if not tasks:
        return [{} for _ in named]
    ctx = app.current_context(ctx, uow)
    reach = ScopeReach(app, ctx, uow, 'tasks_get',
                       global_gate=lambda current, unit: task_context(current, {'scope': 'global'}, unit))
    people, entries, results = People(uow), {}, []
    for found in named:
        readable = [task for task in dict.fromkeys(tasks[value] for value in found if value in tasks)
                    if reach.can_read(task[0])]
        for task in readable[:SHOWN]:
            if task not in entries:
                entries[task] = _entry(uow, task, people)
        results.append({'tasks': [entries[task] for task in readable[:SHOWN]], 'tasks_total': len(readable)}
                       if readable else {})
    _publish(uow, entries.values())
    return results


def _named(refs, text):
    """The ids one event or message names, structural references first, then the words of its text in order."""
    words = list(dict.fromkeys(word.casefold() for word in WORD.findall(text or '')))
    if len(words) > TEXT_CANDIDATES:
        # Plain words give way first to what has a digit or a '-'; what is kept stays in the order of the text.
        kept = set(sorted(words, key=str.isalpha)[:TEXT_CANDIDATES])
        words = [word for word in words if word in kept]
    return [ref['id'] for ref in refs or () if ref.get('type') == 'task' and ref.get('id')] + words


def _select(connection, sql, values):
    for start in range(0, len(values), CHUNK):
        part = values[start:start + CHUNK]
        yield from connection.execute(sql.format(marks=','.join('?' * len(part))), part)


def _find(connection, values):
    """``{named value: (project_id, task_id)}`` for the values that are a Task's id or its public id, in either case."""
    values = list(dict.fromkeys(values))
    public = {row[0].casefold(): row[1] for row in _select(
        connection, "SELECT id,target FROM public_ids WHERE kind='task' AND id IN ({marks})",
        [value for value in values if len(value) == public_ids.LENGTH])}
    targets = {value: public.get(value.casefold(), value) for value in values}
    rows = {row[1].casefold(): (row[0], row[1]) for row in _select(
        connection, 'SELECT project_id,id FROM tasks WHERE id COLLATE NOCASE IN ({marks})',
        list(dict.fromkeys(targets.values())))}
    return {value: rows[target.casefold()] for value, target in targets.items() if target.casefold() in rows}


def _entry(uow, task, people):
    project_id, task_id = task
    row = uow.repository('tasks', project_id=project_id).get(task_id)
    closed = closed_at(uow, row)
    workers = [{'id': worker['id'], 'name': worker['display_name'], 'kind': worker['kind'],
                **({'inactive': True} if worker.get('inactive') else {})}
               for worker in project_workers(uow, row, people)['workers']]
    return {'id': task_id, 'title': row['title'], 'status': row['status'],
            **({'closed_at': closed} if closed else {}), **({'archived': True} if row['archived'] else {}),
            'workers': workers}


def _publish(uow, entries):
    """Replace the internal ids of the entries with the public ones."""
    pairs = [('task', entry['id']) for entry in entries]
    pairs += [('agent' if worker['kind'] == 'agent' else None, worker['id']) for entry in entries for worker in entry['workers']]
    names = public_names.names(uow, pairs)
    for entry in entries:
        entry['id'] = names.get(entry['id'], entry['id'])
        for worker in entry['workers']:
            del worker['kind']
            worker['id'] = names.get(worker['id'], worker['id'])
