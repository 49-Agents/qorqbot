"""What a session leaves behind: the "working" Tasks nobody is on once it is over, named for its manager to decide about.

Nothing about them changes. Only Tasks the manager may read are named."""
from __future__ import annotations

import logging

from qorqut_operations.contracts import DomainError
from qorqut_operations.records.locate import ScopeReach
from qorqut_operations.tasks.scope import task_context
from qorqut_operations.tasks.workers import left_behind

from qorqut.composition import public_ids

LOG = logging.getLogger(__name__)

SHOWN = 10          # Tasks named; the rest are counted, and tasks_overview lists them by holder
TITLE_LIMIT, STEP_LIMIT = 180, 120


def _cut(text, limit) -> str:
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def unattended(app, uow, manager_id, session_id) -> dict:
    """``{"unattended_tasks": [{id, title, next_step}], "unattended_tasks_more": n}``; ``{}`` when there is none."""
    found = left_behind(uow, session_id)
    if not found:
        return {}
    try:
        ctx = app.policy.context_for(manager_id, project_id=None, review_project_id=None, uow=uow)
        reach = ScopeReach(app, ctx, uow, 'tasks_get',
                           global_gate=lambda current, unit: task_context(current, {'scope': 'global'}, unit))
        found = [task for task in found if reach.can_read(task['project_id'])]
    except DomainError:
        LOG.warning('session %s: what it left could not be checked for its manager', session_id, exc_info=True)
        return {}
    if not found:
        return {}
    names = public_ids.names(uow, [('task', task['id']) for task in found[:SHOWN]])
    entries = [{'id': names.get(task['id'], task['id']), 'title': _cut(task['title'], TITLE_LIMIT),
                **({'next_step': _cut(task['next_step'], STEP_LIMIT)} if task['next_step'] else {})}
               for task in found[:SHOWN]]
    more = len(found) - len(entries)
    return {'unattended_tasks': entries, **({'unattended_tasks_more': more} if more else {})}


def lines(left) -> str:
    """The same as the lines an update's text ends with; empty when there is nothing."""
    if not left:
        return ''
    rows = [f'- {task["id"]} {task["title"]}' + (f' | next: {task["next_step"]}' if task.get('next_step') else '')
            for task in left['unattended_tasks']]
    if left.get('unattended_tasks_more'):
        rows.append(f'and {left["unattended_tasks_more"]} more: tasks_overview view=holders')
    return '\n\nStill "working", and nobody else is on them:\n' + '\n'.join(rows)
