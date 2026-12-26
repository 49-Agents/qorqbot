from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import threading
import uuid

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import (PAGE, UUID, PlanBuilder, apply_records, page, ref, schema, timestamp,
                                                 utc_clock)
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.project_lifecycle import active_project_ids
from qorqut_operations.records.references import Ref, References
from qorqut_operations.storage.database import labelled
from qorqut_operations.tasks.scope import task_context, task_namespace
from qorqut_system import processes as _processes

from qorqut.composition.locations import agent_workspace_of
from . import attention as boards
from .global_scope import active_global, current_globals, effective_project_ids
from .roles import ORDUBASHY_ROLE

STALE_SECONDS = 180
WORK_STALE_SECONDS = 7200
LEGACY_TEXT_LIMIT = 300
RUNTIMES = ('claude-code', 'codex')
CHECK_STATES = ('unobserved', 'checked', 'correction_sent', 'unavailable', 'capacity')
WORK_ITEM = schema({'project_id': {'anyOf': [UUID, {'type': 'null'}]},
                    'task_id': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                    'summary': {'type': 'string'}, 'blocked_reason': {'type': 'string'}}, ())
WORK_PATCH = schema({'action': {'enum': ['add', 'replace', 'remove']},
                     'item_key': {'type': 'string', 'pattern': '^[0-9a-f]{16}$'}, 'item': WORK_ITEM}, ('action',))


def work_item_keys(items):
    """Valid only for the work revision the items were read at."""
    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)

    keys, seen = [], {}
    for item in map(plain, items):
        text = canonical(item)
        ordinal = seen[text] = seen.get(text, -1) + 1
        keys.append(hashlib.sha256(canonical([item, ordinal]).encode('utf-8')).hexdigest()[:16])
    if len(set(keys)) < len(keys):
        raise DomainError('work_item_key_collision', 'Current work item keys collided; reread this session')
    return keys


def _own_work_only(ctx, args):
    if ctx.principal_kind != 'agent' or args.get('agent_id') not in (None, ctx.principal_id):
        raise DomainError('forbidden', 'Only agents declare their own current work')


class AgentActivity:
    def __init__(self, runtime, *, clock=utc_clock):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock
        self._stop = threading.Event()
        self._thread = None

    def register(self):
        common = dict(scope_kinds=frozenset({'project', 'global'}), global_capability='read_global_context',
                      supports_signoff=False, resolve_namespace=task_namespace)
        scope = {'scope': {'enum': ['project', 'global']}, 'agent_id': UUID}
        self.app.registry.register(OperationDescriptor(
            'agents_activity_list', schema({
                **PAGE, **scope, 'role_id': {'type': 'string', 'maxLength': 100}, 'session_id': UUID}),
            **common, effect_kind='read', read=lambda ctx, args, options, uow: self.list(ctx, args, uow),
            description=instruction_text('activity-read-current-agent-sessions-and-declared-work-in')))
        update = schema({**scope, 'session_id': UUID, 'items': {'type': 'array', 'maxItems': 10, 'items': WORK_ITEM},
                         'patch': {'type': 'array', 'maxItems': 10, 'items': WORK_PATCH},
                         'replace_current': {'type': 'boolean'},
                         'expected_work_revision': {'type': 'integer', 'minimum': 0}}, ('expected_work_revision',))
        self.app.registry.register(OperationDescriptor(
            'agent_work_update', update | {'oneOf': [{'required': [one], 'not': {'required': [other]}}
                                                     for one, other in (('items', 'patch'), ('patch', 'items'))]},
            **common, prepare=self.prepare, apply=self.apply,
            description=instruction_text('activity-replace-or-explicitly-confirm-your-session-s-current'),
            # An item's project is found from its Task; an item without a Task is Global.
            complete_references=References(*(Ref(path, kind='task', id_key='task_id')
                                             for path in (('items', '*'), ('patch', '*', 'item'))))))
        return self

    def scopes(self, ctx, uow):
        connection = uow.connection
        if ctx.principal_kind == 'human':
            installation = uow.repository('installation').get('service')
            if not installation or installation['owner_principal_id'] != ctx.principal_id:
                raise DomainError('forbidden', 'Agent activity requires the installation owner')
            return {None, *active_project_ids(connection)}
        agent = ctx.principal_kind == 'agent'
        reached = effective_project_ids(connection, ctx.principal_id) if agent else active_project_ids(connection)
        scopes = set(ctx.allowed_project_ids) & reached
        if 'read_global_context' in ctx.global_capabilities and (
                not agent or active_global(connection, ctx.principal_id) is not None):
            scopes.add(None)
        return scopes

    def allowed(self, ctx, project, operation, uow, *, cache=None, scopes=None):
        """The context for reading ``project``; ``cache`` keeps the answer, a refusal as None."""
        key = (project, operation)
        cache = {} if cache is None else cache
        if key not in cache:
            if project not in (self.scopes(ctx, uow) if scopes is None else scopes):
                raise DomainError('forbidden', 'Work item is outside your current scope')
            selected = replace(ctx, project_id=project, review_project_id=project)
            descriptor = self.app.registry.get(operation)
            if project is not None:
                descriptor = replace(descriptor, global_capability=None)
            cache[key] = None
            self.app.authorize(selected, descriptor, (), uow, namespace='project:' + project if project else 'global')
            cache[key] = selected
        if cache[key] is None:
            raise DomainError('forbidden', 'Source access is not permitted')
        return cache[key]

    def register_session(self, ctx, registration_id, session_id, runtime):
        """False for an integration without a native session UUID or with another runtime; it stays usable."""
        try:
            session_id = str(uuid.UUID(session_id))
        except (ValueError, TypeError):
            return False
        if runtime not in RUNTIMES:
            return False
        agent = ctx.principal_id
        with self.app.database.read() as uow:
            known = uow.connection.execute(
                'SELECT registration_id,runtime FROM agent_activity WHERE agent_id=? AND session_id=?',
                (agent, session_id)).fetchone()
            if known and tuple(known) == (registration_id, runtime):
                return True
        with self.writer(), self.app.database.transaction() as uow:
            self.app.ensure_writes_open(uow)
            machine = uow.repository('machine_registrations').get(registration_id, required=True)
            if machine['principal_id'] != agent:
                raise DomainError('forbidden', 'Session belongs to another agent')
            uow.connection.execute(
                'INSERT INTO agent_activity(agent_id,session_id,registration_id,runtime,activity_at) VALUES(?,?,?,?,?) '
                'ON CONFLICT(agent_id,session_id) DO NOTHING',
                (agent, session_id, registration_id, runtime, timestamp(self.clock)))
        return True

    def writer(self):
        admission = self.app.writer_admission
        return admission.writer() if admission else nullcontext()

    @staticmethod
    def patched_items(items, patches):
        def invalid(message):
            return DomainError('validation_error', message)

        stored = [dict(item) for item in items]
        positions = {key: index for index, key in enumerate(work_item_keys(stored))}
        changed, added, after = {}, [], []  # changed: position -> new item, or None when removed
        for patch in patches:
            action = patch['action']
            item = plain(patch['item']) if 'item' in patch else None
            if action == 'add':
                if 'item_key' in patch or item is None:
                    raise invalid('Adding current work needs only an item')
                added.append(item)
            else:
                if 'item_key' not in patch or (item is not None) != (action == 'replace'):
                    raise invalid('Replacing needs item_key and item; removing needs item_key only')
                index = positions.get(patch['item_key'])
                if index is None:
                    raise DomainError('work_item_unavailable',
                                      'Current work item key is unavailable; reread this session')
                if index in changed:
                    raise invalid('Patch each current work item at most once')
                changed[index] = item
            if item is not None:
                after.append(item)
        result = [item for index, old in enumerate(stored) if (item := changed.get(index, old)) is not None] + added
        if len(result) > 10:
            raise invalid('Current work supports up to ten items')
        return result, [stored[index] for index in changed], after

    def validate_work_item(self, ctx, item, uow, builder=None, *, asked=None):
        if not item.get('summary', '').strip():
            raise DomainError('validation_error', 'Current work requires a short description')
        if any(len(item.get(name, '')) > LEGACY_TEXT_LIMIT for name in ('summary', 'blocked_reason')):
            raise DomainError('validation_error', f'Session work text is limited to {LEGACY_TEXT_LIMIT} characters')
        project, task_id = item['project_id'], item.get('task_id')
        self.allowed(ctx, project, 'agents_activity_list', uow, cache=asked)
        if task_id:
            self.allowed(ctx, project, 'tasks_get', uow, cache=asked)
            task = uow.repository('tasks', project_id=project).get(task_id, required=True)
            if builder:
                builder.expect(ref('tasks', task['id'], project), task)

    def _declared(self, ctx, args, row, uow, builder=None):
        if 'patch' in args:
            items, before, after = self.patched_items(row['items_json'], args['patch'])
            touched = [*before, *after]
        else:
            items = touched = plain(args['items'])
        asked = {}
        for item in touched:
            self.validate_work_item(ctx, item, uow, builder, asked=asked)
        return items

    @staticmethod
    def _work_row(ctx, args, uow):
        key = {'agent_id': ctx.principal_id, 'session_id': args['session_id']}
        row = uow.repository('agent_activity').get(key, required=True)
        if row['revision'] != args['expected_work_revision']:
            raise DomainError('revision_conflict', 'Read your current work revision before replacing it')
        return key, row

    def prepare(self, ctx, args, options, uow):
        _own_work_only(ctx, args)
        if args.get('session_id') is None:
            raise DomainError('validation_error', 'Current work is declared for an exact native session_id')
        ctx = task_context(ctx, args, uow)
        key, row = self._work_row(ctx, args, uow)
        builder = PlanBuilder(ctx, 'agent_work_update', args, 'Update current work', clock=self.clock,
                              namespace=task_namespace(ctx, args),
                              affected_scope={'kind': 'agent', 'agent_id': ctx.principal_id})
        if ('items' in args) == ('patch' in args):
            raise DomainError('validation_error', 'Provide exactly one of items or patch')
        items = plain(self._declared(ctx, args, row, uow, builder))
        tasks = [(item['project_id'], item['task_id']) for item in items if item.get('task_id')]
        if len(set(tasks)) < len(tasks):
            raise DomainError('validation_error', 'List each task once per session')
        values = {'items_json': items, 'work_reviewed_at': builder.at}
        if items != row['items_json']:
            values['work_updated_at'] = builder.at
        builder.record('agent_activity', key, row, values)
        return builder.build()

    def apply(self, ctx, plan, uow):
        args = plan.arguments
        _own_work_only(ctx, args)
        ctx = task_context(ctx, args, uow)
        key, row = self._work_row(ctx, args, uow)
        self._declared(ctx, args, row, uow)
        apply_records(ctx, plan, uow)
        self.mark_reviewed(ctx.principal_id, args['session_id'], uow)
        row = uow.repository('agent_activity').get(key)
        return {'session_id': row['session_id'], 'work_revision': row['revision'],
                'work_updated_at': row['work_updated_at'], 'work_reviewed_at': row['work_reviewed_at']}

    def mark_reviewed(self, agent_id, session_id, uow):
        """Notes for the completion checks that the declaration was looked at in the session's present turn."""
        from .checkpoints import native_checkpoint
        native = native_checkpoint(self.runtime, agent_id, session_id) or {'root_turn_id': None, 'dirty_sequence': 0}
        uow.connection.execute('UPDATE agent_activity SET work_reviewed_turn=?,work_reviewed_sequence=? '
                               'WHERE agent_id=? AND session_id=?',
                               (native['root_turn_id'], native['dirty_sequence'], agent_id, session_id))

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._observe, name='agent-activity', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is None:
            return
        self._thread.join(timeout=3)
        if self._thread.is_alive():
            raise TimeoutError('Agent activity observation is still draining')
        self._thread = None

    def _observe(self):
        while not self._stop.is_set():
            try:
                self.sample()
            except Exception:
                logging.getLogger(__name__).warning(
                    'Agent activity observation failed; last-seen timestamps remain unchanged')
            self._stop.wait(60)

    def sample(self):
        """Records what each session's state file says, and returns the time of the last work review to the hook."""
        from qorqut.bootstrap.activity_hook import owner_alive, safe_path, write_state
        with labelled(self.app.database, 'agents.activity.sample'), self.app.database.read() as uow:
            rows = uow.connection.execute('SELECT s.* FROM agent_activity s JOIN agent_profiles a '
                                          "ON a.agent_id=s.agent_id WHERE a.status='active'").fetchall()
        boot, namespace, now = _processes.boot_id_plain(), _processes.namespace_id(), timestamp(self.clock)
        observations, tools, pids = [], [], None

        def moment(seconds):
            return datetime.fromtimestamp(seconds, tz=self.clock().tzinfo).isoformat()

        for row in rows:
            agent, session = row['agent_id'], row['session_id']
            path = agent_workspace_of(self.runtime.paths, agent) / '.qorqut/activity' / (session + '.json')
            try:
                if not safe_path(path) or not path.is_file() or path.stat().st_size > 8192:
                    continue
                data = json.loads(path.read_text())
                sequence, owner, here = data.get('sequence'), data.get('owner'), data.get('boot_id') == boot
                if (any(data.get(key) != row[key] for key in ('agent_id', 'registration_id', 'session_id', 'runtime'))
                        or data.get('state') not in ('running', 'idle', 'offline', 'unknown')
                        or type(sequence) is not int or not max(row['sequence'], 1) <= sequence < 2**63):
                    continue
                if here and owner and data.get('pid_namespace') != namespace:
                    pids = self.namespace_pids() if pids is None else pids
                    pid, *rest = owner.split(':')
                    host_pid = pids.get((data.get('pid_namespace'), pid))
                    if host_pid is None:
                        continue  # Cannot be verified: unknown, not confirmed offline.
                    owner = ':'.join([host_pid, *rest])
                alive = here and owner and owner_alive(owner)
                state = data['state'] if alive else 'offline' if owner or data['state'] == 'offline' else 'unknown'
                if state == 'offline' == row['state'] and sequence == row['sequence']:
                    continue
                checkpoint = data.get('checkpoint', {})
                check_state, checked_at = checkpoint.get('state'), checkpoint.get('checked_at')
                observations.append((
                    state, sequence, now if alive or state == 'offline' else row['last_seen_at'],
                    moment(data['activity_at']), check_state if check_state in CHECK_STATES else 'unobserved',
                    None if checked_at is None else moment(checked_at), agent, session, sequence))
                tool = data.get('genuine_tool_activity')
                if alive and isinstance(tool, dict) and isinstance(tool.get('tool_id'), str):
                    tools.append((agent, session, f"tool:{row['registration_id']}:{session}:{tool['tool_id']}",
                                  datetime.fromtimestamp(tool['at'], tz=timezone.utc).isoformat()))
                reviewed_at = row['work_reviewed_at'] or row['work_updated_at']
                if reviewed_at:
                    write_state(path.with_name(session + '.feedback.json'),
                                {'work_updated_at': datetime.fromisoformat(reviewed_at).timestamp()})
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                continue
        if not observations:
            return
        from .attention_delivery import record_attention_activity
        with self.writer(), self.app.database.transaction(operation="agents_activity.sample") as uow:
            self.app.ensure_writes_open(uow)
            uow.connection.executemany(
                'UPDATE agent_activity SET state=?,sequence=?,last_seen_at=?,activity_at=?,checkpoint_state=?,'
                'checkpoint_checked_at=? WHERE agent_id=? AND session_id=? AND sequence<=?', observations)
            for agent, session, event_key, at in tools:
                binding = uow.connection.execute('SELECT consumer_id FROM native_session_owners WHERE agent_id=?',
                                                 (agent,)).fetchone()
                if binding and binding['consumer_id'] == session and boards.enrolled_board(uow, agent):
                    record_attention_activity(uow, agent, 'agent_activity', at, event_key,
                                              attention=self.app.ordubashy_attention)
            # Old offline sessions go, but never the agent's newest one.
            uow.connection.execute(
                "DELETE FROM agent_activity WHERE state='offline' AND activity_at<? AND session_id<>(SELECT s.session_id "
                'FROM agent_activity s WHERE s.agent_id=agent_activity.agent_id '
                "ORDER BY COALESCE(s.work_updated_at,s.activity_at,'') DESC LIMIT 1)",
                (timestamp(lambda: self.clock() - timedelta(days=7)),))

    @staticmethod
    def namespace_pids():
        """{(pid namespace, pid inside it): host pid}, all as text."""
        return _processes.namespace_pids()

    def work_item(self, ctx, item, uow, access):
        project_id, task_id = item['project_id'], item.get('task_id')

        def linked(task, role):
            return [row[0] for row in uow.connection.execute(
                "SELECT to_id FROM relationships WHERE project_id IS ? AND from_type='task' AND from_id=? AND role=?",
                (project_id, task['id'], role)).fetchall()]

        try:
            self.allowed(ctx, project_id, 'agents_activity_list', uow, **access)
            project = uow.repository('projects').get(project_id) if project_id else None
            result = {**item, 'task_id': task_id, 'title': None, 'task_status': None,
                      'project_slug': project['slug'] if project else None,
                      'project_name': project['name'] if project else 'Global',
                      'blocked': bool(item.get('blocked_reason')), 'blockers': []}
            if not task_id:
                return result
            selected = self.allowed(ctx, project_id, 'tasks_get', uow, **access)
            tasks = uow.repository('tasks', project_id=project_id)
            task = tasks.get(task_id, required=True)
            config, _ = self.runtime.domains.tasks.configuration(selected, uow)
            states = {state['name']: state for state in config['states']}
            for parent in map(tasks.get, linked(task, 'blocked_by')):
                if parent and states[parent['status']]['kind'] != 'closed':
                    result['blockers'].append({'task_id': parent['id'], 'title': parent['title'],
                                               'status': parent['status'],
                                               'assignee_ids': linked(parent, 'assigned_to')})
            result.update(title=task['title'], task_status=task['status'], blocked=bool(
                result['blocked'] or result['blockers'] or states[task['status']].get('paused')))
            return result
        except DomainError as error:
            if error.code not in boards.UNREADABLE:
                raise
            return None

    def _session_view(self, ctx, agent_id, session, owner, now, exact, uow, access):
        stored = json.loads(session['items_json'])
        shown = [(index, view) for index, item in enumerate(stored)
                 if (view := self.work_item(ctx, item, uow, access)) is not None]
        checkpoints = getattr(self.runtime, 'checkpoints', None)
        view = {key: session[key] for key in ('session_id', 'runtime', 'last_seen_at', 'work_updated_at',
                                              'work_reviewed_at')}
        view.update(
            state=self.observed_state(session, now), work_revision=session['revision'],
            items=[plain(stored[index]) if exact else item for index, item in shown],
            checkpoint=checkpoints.summary(ctx, agent_id, session, uow) if checkpoints else None,
            inbox_owner=bool(owner and owner['consumer_id'] == session['session_id']),
            work_stale=bool(shown and self.work_stale(session['work_reviewed_at'] or session['work_updated_at'], now)))
        if exact:
            keys, complete = work_item_keys(stored), len(shown) == len(stored)
            view.update(item_keys=[keys[index] for index, _ in shown], items_complete=complete,
                        items_replacement_safe=complete)
        return view

    def list(self, ctx, args, uow):
        ctx = task_context(self.app.current_context(ctx, uow), args, uow)
        exact, wanted, execute = args.get('session_id'), args.get('agent_id'), uow.connection.execute
        if exact:
            if ctx.principal_kind != 'agent' or args.get('agent_id', ctx.principal_id) != ctx.principal_id:
                raise DomainError('forbidden', 'An exact session read is available only for your own native session')
            if args.get('cursor'):
                raise DomainError('validation_error', 'An exact session read does not use pagination')
            wanted = ctx.principal_id
        scopes = self.scopes(ctx, uow)
        if args.get('scope') != 'global' and ctx.project_id is not None:
            scopes &= {ctx.project_id}
        candidates = []
        for row, profile in current_globals(uow.connection, by_name=True) if scopes else ():
            role_id = profile['role']['id']
            if wanted in (None, row['agent_id']) and args.get('role_id', role_id) == role_id:
                candidates.append({'id': row['agent_id'], 'agent_id': row['agent_id'], 'name': row['name'],
                                   'display_name': profile.get('display_name'), 'role_id': role_id})
        selected, cursor = page(
            candidates, {'limit': 100, **args, 'principal_id': ctx.principal_id,
                         'scopes': sorted(scope or '' for scope in scopes)},
            ctx.project_id, 'agents_activity_list', key=lambda row: (row['name'], row['agent_id']), reverse=False)
        now, access, agents = self.clock(), {'cache': {}, 'scopes': scopes}, []
        for row in selected:
            agent_id = row['agent_id']
            owner = execute('SELECT * FROM native_session_owners WHERE agent_id=?', (agent_id,)).fetchone()
            inbox = self.nudge(agent_id)
            if exact:
                stored = execute('SELECT * FROM agent_activity WHERE agent_id=? AND session_id=?',
                                 (agent_id, exact)).fetchall()
                if not stored:
                    raise DomainError('not_found', 'Current work session is unavailable')
            else:
                stored = execute('SELECT * FROM agent_activity WHERE agent_id=? ORDER BY '
                                 "COALESCE(last_seen_at,work_updated_at,activity_at,'') DESC LIMIT 20",
                                 (agent_id,)).fetchall()
            sessions = [self._session_view(ctx, agent_id, session, owner, now, exact, uow, access)
                        for session in stored]
            state, availability = self.agent_state({session['state'] for session in sessions}, owner)
            agents.append({
                **{key: row[key] for key in ('agent_id', 'name', 'display_name', 'role_id')}, 'project_id': None,
                'project_slug': None, 'project_name': 'Global', 'state': state, 'sessions': sessions, 'inbox': inbox,
                'last_seen_at': max((session['last_seen_at'] for session in sessions if session['last_seen_at']),
                                    default=None),
                'availability': availability})
        return {'agents': agents, 'next_cursor': cursor, 'as_of': timestamp(self.clock)}

    @staticmethod
    def observed_state(session, now):
        if session['state'] == 'offline':
            return 'offline'
        seen = session['last_seen_at']
        fresh = seen and 0 <= (now - datetime.fromisoformat(seen)).total_seconds() <= STALE_SECONDS
        return session['state'] if fresh else 'unknown'

    def agent_state(self, states, owner):
        state = next((name for name in ('running', 'idle', 'unknown', 'offline') if name in states), 'unknown')
        availability = self.availability(state, owner)
        return availability if availability in ('asleep', 'off') else state, availability

    def presence(self, ctx):
        """Each agent's ``state`` as ``list`` reports it, without anything else that ``list`` reads."""
        with labelled(self.app.database, 'agents_presence'), self.app.database.read() as uow:
            ctx = task_context(self.app.current_context(ctx, uow), {'scope': 'global'}, uow)
            self.allowed(ctx, None, 'agents_activity_list', uow)
            now, states = self.clock(), {}
            owners = {row['agent_id']: row for row in uow.connection.execute(
                'SELECT agent_id,desired_state FROM native_session_owners')}
            for row in uow.connection.execute(
                    'SELECT agent_id,state,last_seen_at FROM (SELECT agent_id,state,last_seen_at,ROW_NUMBER() OVER ('
                    "PARTITION BY agent_id ORDER BY COALESCE(last_seen_at,work_updated_at,activity_at,'') DESC) AS newest "
                    "FROM agent_activity WHERE agent_id IN (SELECT agent_id FROM agent_profiles WHERE status='active')) "
                    'WHERE newest<=20'):
                states.setdefault(row['agent_id'], set()).add(self.observed_state(row, now))
            agents = [{'agent_id': agent, 'state': self.agent_state(states.get(agent, ()), owners.get(agent))[0]}
                      for agent in [row['agent_id'] for row, _ in current_globals(uow.connection, by_name=True)]]
            return {'agents': agents, 'as_of': timestamp(self.clock)}

    def availability(self, state, owner):
        from qorqut.native_chat import liveness
        opener = getattr(getattr(self.runtime, 'native_chat', None), 'opener', None)
        if opener is None:
            return None
        return liveness.availability(open_session=state in ('running', 'idle'), can_open=opener.managed is not None,
                                     desired_state=owner['desired_state'] if owner else None)

    @staticmethod
    def work_stale(reviewed_at, now):
        return not reviewed_at or (now - datetime.fromisoformat(reviewed_at)).total_seconds() > WORK_STALE_SECONDS

    def nudge(self, agent_id):
        from qorqut.native_chat.nudges import delivery_view
        return delivery_view(getattr(self.runtime, 'inbox_nudges', None), agent_id)

    def startup(self, principal, config, *, include_material=False):
        """The team's current work, for Ordubashy only; with ``include_material`` as (text, material)."""
        text, material = self._team_summary(principal) if config['role']['id'] == ORDUBASHY_ROLE else ('', [])
        return (text, material) if include_material else text

    def _team_summary(self, principal):
        ctx = self.runtime.resolver.invocation_context(principal)
        with self.app.database.read() as uow:
            try:
                self.allowed(ctx, ctx.project_id, 'agents_activity_list', uow)
                data = self.list(ctx, {'limit': 20, 'scope': 'global'}, uow)
            except DomainError:
                return 'Team activity unavailable; use agents_activity_list when authorized.', None
        team = [agent for agent in data['agents'] if agent['agent_id'] != principal.id]
        if not team and not data['next_cursor']:
            return '', []
        lines, material = ['TEAM CURRENT WORK (observed sessions; descriptions are agent-reported):'], []
        for agent in team:
            sessions = agent['sessions']
            items = [item for session in sessions for item in session['items']]
            material.append({'agent_id': agent['agent_id'], 'items': items})
            work = '; '.join(item['summary'] + (' (blocked)' if item['blocked'] else '') for item in items)[:220]
            unresolved = max(((session.get('checkpoint') or {}).get('outstanding_count', 0) for session in sessions),
                             default=0)
            lines.append(f"{agent['project_name']} / {agent['name']} [{agent['agent_id']}]: {agent['state']}; "
                         f"{work or 'no current work declared'}; inbox {agent['inbox']['state']}; "
                         f"last seen {agent['last_seen_at'] or 'never'}"
                         + ('; work declaration stale' if any(session['work_stale'] for session in sessions) else '')
                         + (f'; {unresolved} unresolved completion checks (inspect agents_activity_list)'
                            if unresolved else ''))
        if data['next_cursor']:
            lines.append('More agents: call agents_activity_list and follow next_cursor for the full team.')
        return '\n'.join(lines), material
