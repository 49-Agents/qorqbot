"""The "working" Tasks nobody is on once a session is over, named (only where its manager may read them)."""
import logging

from qorqut_operations.contracts import DomainError
from qorqut_operations.records.locate import ScopeReach
from qorqut_operations.tasks.scope import task_context
from qorqut_operations.tasks.workers import left_behind

from qorqut.composition import public_ids
from qorqut.workflow_runs.inbox import clip

LOG = logging.getLogger(__name__)

SHOWN = 10


def unattended(app, uow, manager_id, session_id) -> dict:
    """``{"unattended_tasks": [{id, title, next_step}], "unattended_tasks_more": n}``; ``{}`` when there is none."""
    tasks = left_behind(uow, session_id)
    if tasks:
        try:
            ctx = app.policy.context_for(manager_id, project_id=None, review_project_id=None, uow=uow)
            reach = ScopeReach(app, ctx, uow, 'tasks_get',
                               global_gate=lambda current, unit: task_context(current, {'scope': 'global'}, unit))
            tasks = [task for task in tasks if reach.can_read(task['project_id'])]
        except DomainError:
            LOG.warning('session %s: what it left could not be checked for its manager', session_id, exc_info=True)
            return {}
    if not tasks:
        return {}
    named = public_ids.names(uow, [('task', task['id']) for task in tasks[:SHOWN]])
    entries = []
    for task in tasks[:SHOWN]:
        entry = {'id': named.get(task['id'], task['id']), 'title': clip(task['title'], 180)}
        if task['next_step']:
            entry['next_step'] = clip(task['next_step'], 120)
        entries.append(entry)
    found = {'unattended_tasks': entries}
    if len(tasks) > SHOWN:
        found['unattended_tasks_more'] = len(tasks) - SHOWN
    return found


def lines(over) -> str:
    """``unattended`` as the lines an update's text ends with."""
    if not over:
        return ''
    text = '\n\nStill "working", and nobody else is on them:'
    for task in over['unattended_tasks']:
        step = task.get('next_step')
        text += f'\n- {task["id"]} {task["title"]}' + (f' | next: {step}' if step else '')
    more = over.get('unattended_tasks_more')
    if more:
        text += f'\nand {more} more: tasks_overview view=holders'
    return text
