"""Compose the startup briefing and its material work state for an opening or wake."""

from dataclasses import replace
import hashlib
import json
import logging

from qorqut_operations.contracts import DomainError, InvocationOptions, Principal
from qorqut_operations.tasks.schema import CLOSED_STATES

LOG = logging.getLogger(__name__)
TAG = 'qorqut-startup-briefing'
CHARACTERS = 20_000
POINTER = ('Your startup briefing could not be included here. Before work, call agent_context_get with '
           'inventory=true (follow next_cursor) and, when you are authorized, agents_activity_list.')
VOLATILE = frozenset({'next_cursor', 'context_hash', 'inbox', 'complete', 'created_at', 'updated_at',
                      'updated_sequence', 'last_seen_at', 'as_of'})


def _stable(value):
    if isinstance(value, dict):
        return {key: _stable(item) for key, item in value.items() if key not in VOLATILE}
    if isinstance(value, list):
        items = [_stable(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))
    return value


def projection(material):
    """Only the work in the rendered briefing; observations and continuation handles do not change it."""
    inventory = material.get('inventory')
    if not isinstance(inventory, dict) or 'startup_inventory' not in inventory:
        return None
    page = inventory['startup_inventory']
    page = {key: value for key, value in page.items() if key != 'unavailable'}
    unavailable = [item for item in inventory['startup_inventory'].get('unavailable', []) if item.get('queue') != 'inbox']
    page['unavailable'] = unavailable
    management = material.get('management')
    if management:
        health = management['coordinator']
        keys = ('id', 'source_title', 'attention_destination', 'source_type', 'source_id', 'deadline',
                'disposition', 'source_state', 'source_status_revision')
        management = {'coordinator': {'principal_id': health['principal_id'], 'configured': health['configured']},
                      'items': [{key: item.get(key) for key in keys} for item in management['items']]}
    return _stable({'inventory': page, 'team': material.get('team'), 'management': management})


def compose(runtime, agent_id):
    """Return the text, hash and page of tasks, or a pointer with no remembered state."""
    resolver = getattr(runtime, 'resolver', None)
    if not callable(getattr(resolver, 'start_briefing', None)):
        return POINTER, None, []
    try:
        with resolver.require_agentic_view().read_snapshot():
            principal = Principal(agent_id, 'agent')
            data = resolver.resolve_agent_config(principal, include_preparation=False).to_dict()
            work = resolver.start_briefing(principal, data, include_material=True)
        rendered = work.get('rendered') if isinstance(work, dict) else None
        if not isinstance(rendered, str) or not rendered.strip() or len(rendered) > CHARACTERS:
            return POINTER, None, []
        material = work.get('material')
        state = projection(material) if isinstance(material, dict) else None
        if state is None:
            return rendered.strip(), None, []
        encoded = json.dumps(state, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        page = material['inventory']['startup_inventory']
        tasks = [{key: task.get(key) for key in ('id', 'title', 'project_id')} for task in page['tasks']]
        return rendered.strip(), hashlib.sha256(encoded).hexdigest(), tasks
    except Exception:  # noqa: BLE001 - an unavailable briefing must not prevent opening
        LOG.info('The startup briefing of %s could not be composed', agent_id, exc_info=True)
        return POINTER, None, []


def removed(runtime, agent_id, previous, current):
    """Describe previously shown tasks that are no longer among the agent's open assignments."""
    present = {task['id'] for task in current}
    missing = [task for task in previous if task['id'] not in present]
    if not missing:
        return []
    resolver = runtime.resolver
    context = resolver.startup_context
    app = context.app
    principal = Principal(agent_id, 'agent')
    ctx = resolver.invocation_context(principal)
    with app.database.read() as uow:
        marks = ','.join('?' for _ in missing)
        states = ','.join('?' for _ in CLOSED_STATES)
        assigned = {row[0] for row in uow.connection.execute(
            f"SELECT t.id FROM tasks t WHERE t.id IN ({marks}) AND t.archived=0 AND t.status NOT IN ({states}) "
            "AND EXISTS (SELECT 1 FROM relationships r WHERE r.project_id IS t.project_id AND r.from_type='task' "
            "AND r.from_id=t.id AND r.role='assigned_to' AND r.to_id=?)",
            (*[task['id'] for task in missing], *CLOSED_STATES, agent_id))}
        lines = []
        for old in missing:
            if old['id'] in assigned:
                continue
            try:
                project = old['project_id']
                selected = ctx.select_project(project) if project is not None else replace(ctx, project_id=None, review_project_id=None)
                selected = app.current_context(selected, uow)
                args = {'task_id': old['id'], **({'scope': 'global'} if project is None else {})}
                descriptor = app.registry.get('tasks_get')
                app.authorize(selected, descriptor, (), uow, namespace=app.namespace(selected, descriptor, args))
                task = descriptor.read(selected, args, InvocationOptions(), uow)['task']
                names = [person.get('name') or person.get('id') for person in task.get('assignees', [])]
                if task.get('archived'):
                    status = 'now archived'
                elif task.get('closed'):
                    status = 'now closed'
                elif names:
                    status = 'now assigned to ' + ', '.join(names)
                else:
                    status = 'now unassigned'
            except DomainError:
                status = 'now not readable by you'
            title = json.dumps(old['title'], ensure_ascii=False)
            lines.append(f"No longer in your open work: {old['id']} {title}: {status}. Read it with tasks_get before acting on it.")
            if len(lines) == 10:
                break
        return lines


def wrap(text):
    return f'<{TAG}>\n{text}\n</{TAG}>'
