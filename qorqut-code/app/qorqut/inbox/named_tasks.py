import re

from qorqut_operations.records import public_ids
from qorqut_operations.records.locate import ScopeReach
from qorqut_operations.tasks.lifecycle import closed_at
from qorqut_operations.tasks.scope import task_context
from qorqut_operations.tasks.workers import People, project_workers

from qorqut.composition import public_ids as public_names

SHOWN = 5
# Ordinary five- and six-letter words look like ids, so this exceeds what the longest message holds.
TEXT_CANDIDATES = 4000
CHUNK = 500
# A whole word shaped like a UUID or a public id in either case; no part of a longer or hyphenated word.
LETTERS = public_ids.ALPHABET + public_ids.ALPHABET.upper()
WORD = re.compile(rf'(?<![\w-])(?:(?i:{public_ids.INTERNAL_UUID.pattern})|[{LETTERS}]{{5,{public_ids.LENGTH}}})(?![\w-])')


def named_tasks(app, ctx, uow, *, refs=(), text=''):
    """``{"tasks": [at most SHOWN], "tasks_total": N}`` for ``task`` refs (first) and ids in ``text``, or ``{}``."""
    return named_tasks_each(app, ctx, uow, [(refs, text)])[0]


def named_tasks_each(app, ctx, uow, mentions):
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
        shown = []
        for task in readable[:SHOWN]:
            if task not in entries:
                entries[task] = _entry(uow, task, people)
            shown.append(entries[task])
        results.append({'tasks': shown, 'tasks_total': len(readable)} if readable else {})
    _publish(uow, entries.values())
    return results


def _named(refs, text):
    words = list(dict.fromkeys(word.casefold() for word in WORD.findall(text or '')))
    if len(words) > TEXT_CANDIDATES:
        # Over the limit, plain words give way first; the text order is kept.
        kept = set(sorted(words, key=str.isalpha)[:TEXT_CANDIDATES])
        words = [word for word in words if word in kept]
    return [ref['id'] for ref in refs or () if ref.get('type') == 'task' and ref.get('id')] + words


def _select(connection, sql, values):
    for start in range(0, len(values), CHUNK):
        part = values[start:start + CHUNK]
        yield from connection.execute(sql.format(marks=','.join('?' * len(part))), part)


def _find(connection, values):
    """``{named value: (project_id, task_id)}``."""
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
                **({'ended': True} if worker.get('ended') else {})}
               for worker in project_workers(uow, row, people)['workers']]
    return {'id': task_id, 'title': row['title'], 'status': row['status'],
            **({'closed_at': closed} if closed else {}), **({'archived': True} if row['archived'] else {}),
            'workers': workers}


def _publish(uow, entries):
    pairs = [('task', entry['id']) for entry in entries]
    pairs += [('agent' if worker['kind'] == 'agent' else None, worker['id'])
              for entry in entries for worker in entry['workers']]
    names = public_names.names(uow, pairs)
    for entry in entries:
        entry['id'] = names.get(entry['id'], entry['id'])
        for worker in entry['workers']:
            del worker['kind']
            worker['id'] = names.get(worker['id'], worker['id'])
