"""The Todo board of the configured Ordubashy.

The Task's recorded workers say who does what; a board entry only follows them, in the transaction of the Task write."""

from dataclasses import replace
from datetime import date, timedelta
import json
import logging
import time

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, page, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, InvocationOptions, Principal, new_id, plain
from qorqut_operations.discussion import emit_event
from qorqut_operations.records.references import KINDS, Ref, References
from qorqut_operations.signoffs.lookup import reference_kind
from qorqut_operations.tasks.workers import People, project_workers

from qorqut.extensions import Extension
from qorqut.management.identity import configured_ordubashy, is_active_installation_owner

LOGGER = logging.getLogger(__name__)
ID = {'type': 'string', 'minLength': 1, 'maxLength': 200}
TASK = schema({'type': {'const': 'task'}, 'id': ID, 'project_id': {'type': ['string', 'null']}}, ('type', 'id'))
REV = {'type': 'integer', 'minimum': 0}
OPEN_WORK_LIMIT = 50
# Work Tasks that are open; the rows of CRM tables and the Tasks of archived projects are records, not work.
OPEN_WORK = (
    "SELECT t.project_id,t.id,t.title,t.status,t.updated_at,t.due,t.snoozed_until,t.worker_ids_json,t.fields_json "
    "FROM tasks t WHERE t.archived=0 AND t.status NOT IN ('done','cancelled') "
    "AND coalesce(json_extract(t.fields_json,'$.\"$task\".task_type'),'task')='task' AND NOT EXISTS "
    "(SELECT 1 FROM projects b WHERE b.id=t.project_id AND b.archived_at IS NOT NULL) AND NOT EXISTS "
    "(SELECT 1 FROM crm_entries e WHERE e.record_task_id=t.id AND e.record_project_id IS t.project_id "
    "AND e.removed=0) ORDER BY t.updated_at,t.id")
CLOCK_FIELDS = ('board_mode', 'board_due_at', 'last_agent_activity_at', 'last_owner_message_at', 'reminder_sequence')
STATUS_ORDER = ('blocked', 'needs_input', 'working', 'open', 'waiting', 'done', 'cancelled')
# Errors of a source the reader may not read, or whose project is archived: it is left out, the read goes on.
UNREADABLE = frozenset({'forbidden', 'policy_denied', 'invalid_policy', 'not_found', 'operation_unavailable',
                        'project_archived'})

# Every table ``counted_tasks`` reads: the board and its Tasks, what blocks them or waits for the owner, and what the agent may
# reach. A test runs it under SQLite's authorizer and fails when it reads a table that is not named here.
COUNT_TABLES = frozenset({
    'attention_memberships', 'tasks', 'relationships', 'signoffs', 'signoff_source_links', 'change_sequences',
    'installation', 'principals', 'agent_profiles', 'artifacts', 'projects',
})
COUNT_SECONDS = 60  # what a count rests on beside the tables, such as an extension's own files, is read again after this


def _signoff_checks(selection):
    """The id of each selected extension with ``private_signoffs`` checks and the tables it says they read, None if it does not."""
    return [(extension.id, getattr(extension, 'private_signoff_tables', None)) for extension in selection.extensions
            if type(extension).private_signoffs is not Extension.private_signoffs]


def count_tables(selection):
    """``COUNT_TABLES`` and those the ``private_signoffs`` checks of the selected extensions read; None when one of them has such
    checks and does not say which."""
    declared = [tables for _, tables in _signoff_checks(selection)]
    return None if None in declared else frozenset(COUNT_TABLES).union(*declared)


def watch(changes, selection):
    """Count the writes of every table a board count reads. The service does this at start, before it serves a request."""
    changes.watch_tables(count_tables(selection) or COUNT_TABLES)
    if silent := [name for name, tables in _signoff_checks(selection) if tables is None]:
        LOGGER.warning('The Todo board is counted anew every time: private_signoff_tables is not declared by %s', ', '.join(silent))


def enrolled_board(uow, agent_id):
    """Only the configured Ordubashy keeps a Todo board."""
    return bool(agent_id and agent_id == configured_ordubashy(uow))


def enrolled_boards(uow):
    coordinator = configured_ordubashy(uow)
    return [coordinator] if coordinator else []


def task_workers(row):
    workers = row.get('worker_ids_json') or []
    return set(json.loads(workers) if isinstance(workers, str) else workers)


def _open(row):
    return row['status'] not in ('done', 'cancelled') and not row.get('archived')


def task_recipients(uow, project_id, task, actor_id):
    """The agents to tell because the Task is on their board; it gives them no right to read it."""
    rows = uow.connection.execute(
        'SELECT DISTINCT agent_id FROM attention_memberships WHERE task_project_id IS ? AND task_id=? '
        'AND task_created_at=?', (project_id, task['id'], task['created_at'])).fetchall()
    return {agent for agent, in rows if agent != actor_id and enrolled_board(uow, agent)}


def board_mode_of(counted):
    if any(item['mode'] == 'normal' for item in counted):
        return 'normal'
    return 'reassess' if counted else 'empty'


def _ref(membership):
    return {'type': 'task', 'id': membership['task_id'], 'project_id': membership['task_project_id']}


def _global(project_id):
    return {'scope': 'global'} if project_id is None else {}


class Attention:
    def __init__(self, runtime):
        self.runtime, self.app = runtime, runtime.application
        self.inbox = runtime.focus.inbox
        self.clock = getattr(self.inbox, 'clock', utc_clock)
        self._counts = {}  # agent id -> (feed position, change marker, valid until, counted at, counted)

    def register(self):
        registry = self.app.registry
        common = dict(supports_signoff=False, scope_kinds=frozenset({'global'}),
                      global_capability='read_global_context', resolve_namespace=lambda ctx, args: 'global')
        shared = {'scope': {'const': 'global'}, 'agent_id': ID}

        def writer(operation):
            return lambda ctx, args, options, uow: self.prepare(operation, ctx, args, uow)

        registry.register(OperationDescriptor('attention_get', schema({
            **shared, 'projection': {
                'enum': ['detail', 'summary'],
                'description': instruction_text('attention-detail-includes-full-tasks-summary-returns-board-rows')},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
            'cursor': {'type': 'string', 'maxLength': 2000}}), **common, effect_kind='read',
            read=lambda ctx, args, options, uow: self.read(ctx, args, uow)))
        registry.register(OperationDescriptor(
            'attention_add', schema({**shared, 'task': TASK, 'expected_revision': REV}, ('task',)), **common,
            complete_references=References(Ref(('task',), kind='task'),
                                           kinds={**KINDS, 'signoff': reference_kind(self.app.signoffs)}),
            prepare=writer('attention_add'), apply=self.apply))
        registry.register(OperationDescriptor(
            'attention_remove', schema({
                **shared, 'membership_id': ID, 'expected_membership_revision': REV,
                'owner_requested': {'type': 'boolean'}, 'rationale': {'type': 'string', 'maxLength': 4000}},
                ('membership_id', 'expected_membership_revision')),
            **common, prepare=writer('attention_remove'), apply=self.apply))
        # The present names; the attention_ ones stay for saved clients and policy overrides.
        registry.register(replace(registry.get('attention_get'), name='todo_get',
                                  read=lambda ctx, args, options, uow: self.read_alias(ctx, args, uow)))
        for name in ('add', 'remove'):
            registry.register(replace(registry.get('attention_' + name), name='todo_' + name,
                                      prepare=writer('todo_' + name)))
        self.app.ordubashy_attention = self
        return self

    def alias_authorize(self, ctx, operation, uow):
        original = self.app.registry.get(operation.replace('todo_', 'attention_', 1))
        self.app.authorize(ctx, original, (), uow, namespace='global')

    def read_alias(self, ctx, args, uow):
        self.alias_authorize(ctx, 'todo_get', uow)
        return self.read(ctx, args, uow)

    def context(self, ctx, args, uow):
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        agent = self.board_target(ctx, args, uow)
        if ctx.principal_kind == 'agent':
            owner = self.inbox.session_owner(ctx, ctx.inbox_session_id, uow)
            registration = ctx.session_registration_id
            if not registration or json.loads(owner['binding_json']).get('registration_id') != registration:
                raise DomainError('inbox_generation_stale', 'Native registration does not match the current binding')
        return ctx, agent

    def board_target(self, ctx, args, uow):
        coordinator = configured_ordubashy(uow)
        if not coordinator:
            raise DomainError('not_found', 'Configured Ordubashy is unavailable')
        if ctx.principal_kind == 'agent':
            if ctx.principal_id != coordinator:
                raise DomainError('forbidden', 'Todo belongs to the configured Ordubashy')
        elif not is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind):
            raise DomainError('forbidden', 'Attention requires the installation owner or Ordubashy')
        if args.get('agent_id') not in (None, coordinator):
            raise DomainError('not_found', 'Todo belongs to the configured Ordubashy')
        return coordinator

    def board_context(self, ctx, agent, uow):
        if ctx.principal_kind == 'agent' and ctx.principal_id == agent:
            return ctx
        return self.app.policy.context_for(agent, project_id=None, review_project_id=None, uow=uow)

    def board_task(self, ctx, agent, ref, uow, **options):
        task = self.task(ctx, ref, uow, **options)
        if ctx.principal_kind != 'agent' or ctx.principal_id != agent:
            self.task(self.board_context(ctx, agent, uow), ref, uow, lifecycle_only=True)
        return task

    def _authorized(self, ctx, project_id, operation, uow):
        ctx = self.app.current_context(replace(ctx, project_id=project_id, review_project_id=project_id), uow)
        descriptor = self.app.registry.get(operation)
        if project_id is not None:
            descriptor = replace(descriptor, global_capability=None)
        self.app.authorize(ctx, descriptor, (), uow, namespace='project:' + project_id if project_id else 'global')
        return ctx, descriptor

    def task(self, ctx, ref, uow, *, lifecycle_only=False, notes=True):
        """``lifecycle_only`` gives the stored row."""
        project_id = ref['project_id']
        ctx, descriptor = self._authorized(ctx, project_id, 'tasks_get', uow)
        args = {'task_id': ref['id'], **_global(project_id), **({} if notes else {'notes_limit': 0})}
        if not lifecycle_only:
            return descriptor.read(ctx, args, InvocationOptions(), uow)['task']
        task = self._tasks(ctx, args, uow).get(ref['id'])
        if task is None:
            raise DomainError('not_found', 'Task is unavailable')
        return task

    @staticmethod
    def _tasks(ctx, args, uow):
        from qorqut_operations.tasks.scope import task_context
        return uow.repository('tasks', project_id=task_context(ctx, args, uow).project_id)

    def write_task(self, ctx, uow, ref, revision, changes):
        """Through the Task engine, so its rules, thread entry, event and board entries are those of ``tasks_update``."""
        ctx, descriptor = self._authorized(ctx, ref['project_id'], 'tasks_update', uow)
        arguments = {'task_id': ref['id'], 'changes': changes, **_global(ref['project_id'])}
        plan = descriptor.prepare(ctx, arguments, InvocationOptions(expected_revision=revision), uow)
        return descriptor.apply(ctx, plan, uow)['task']

    def state(self, uow, agent_id):
        empty = {'agent_id': agent_id, 'revision': 0, 'focus_generation': 0, 'last_agent_activity_at': None,
                 'last_owner_message_at': None, 'board_mode': 'empty', 'board_due_at': None, 'reminder_sequence': 0,
                 'updated_at': None, 'board_reminded_key': None}
        row = uow.connection.execute(f"SELECT {','.join(empty)} FROM agent_attention WHERE agent_id=?",
                                     (agent_id,)).fetchone()
        return dict(row) if row else empty

    def ensure(self, uow, agent):
        uow.connection.execute('INSERT OR IGNORE INTO agent_attention(agent_id,updated_at) VALUES(?,?)',
                               (agent, timestamp(self.clock)))

    def update_clock(self, uow, agent_id, changes):
        """Writes only a real difference: most timer passes find none, and a needless write costs a commit and is
        published as a change."""
        if not set(changes) <= set(CLOCK_FIELDS):
            raise ValueError('Unknown attention clock field')
        if not changes:
            return
        self.ensure(uow, agent_id)
        stored = uow.connection.execute(f"SELECT {','.join(changes)} FROM agent_attention WHERE agent_id=?",
                                        (agent_id,)).fetchone()
        if stored is None or any(type(old) is not type(new) or old != new
                                 for old, new in zip(stored, changes.values())):
            uow.connection.execute(f"UPDATE agent_attention SET {'=?,'.join(changes)}=? WHERE agent_id=?",
                                   (*changes.values(), agent_id))

    def membership_event(self, uow, agent, membership_id, ref, created_at, actor, kind, now, *, owner_requested=False,
                         rationale=''):
        uow.connection.execute(
            'INSERT INTO attention_membership_events(id,agent_id,membership_id,task_project_id,task_id,task_created_at,'
            'actor_id,event_type,owner_requested,rationale,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (new_id(), agent, membership_id, ref['project_id'], ref['id'], created_at, actor, kind,
             int(owner_requested), rationale, now))

    @staticmethod
    def _changed(uow, agent, now):
        uow.connection.execute('UPDATE agent_attention SET revision=revision+1,updated_at=? WHERE agent_id=?',
                               (now, agent))

    def enter(self, uow, agent, ref, created_at, actor_id, now):
        self.ensure(uow, agent)
        membership_id = new_id()
        uow.connection.execute(
            'INSERT INTO attention_memberships(id,agent_id,task_project_id,task_id,task_created_at,created_at) '
            'VALUES(?,?,?,?,?,?)', (membership_id, agent, ref['project_id'], ref['id'], created_at, now))
        self.membership_event(uow, agent, membership_id, ref, created_at, actor_id, 'added', now)
        self._changed(uow, agent, now)
        return membership_id

    def _leave(self, uow, row, actor_id, now, **why):
        self.membership_event(uow, row['agent_id'], row['id'], _ref(row), row['task_created_at'], actor_id, 'removed',
                              now, **why)
        uow.connection.execute('DELETE FROM attention_memberships WHERE id=?', (row['id'],))
        self._changed(uow, row['agent_id'], now)

    def release(self, uow, rows, actor_id, rationale):
        now = timestamp(self.clock)
        for row in rows:
            self._leave(uow, row, actor_id, now, rationale=rationale)
        return len(rows)

    def release_project(self, uow, project_id, actor_id):
        """Inside the archive's own write. No inbox event is sent, and restoring the project adds nothing back."""
        rows = uow.connection.execute('SELECT * FROM attention_memberships WHERE task_project_id=? '
                                      'ORDER BY agent_id,id', (project_id,)).fetchall()
        return self.release(uow, rows, actor_id, 'Project archived')

    def follow_task(self, uow, before, after, actor_id):
        """``before`` is None for a new Task. Only what this write changed is acted on: an older entry of an agent that
        never was a worker stays."""
        row = after['row']
        ref = {'type': 'task', 'id': row['id'], 'project_id': row['project_id']}
        entries = uow.connection.execute('SELECT * FROM attention_memberships WHERE task_project_id IS ? AND task_id=? '
                                         'ORDER BY agent_id,id', (ref['project_id'], ref['id'])).fetchall()
        if not _open(row):
            reason = 'Task archived' if row.get('archived') else 'Task closed'
            return {'added': 0, 'removed': self.release(uow, entries, actor_id, reason)}
        held = task_workers(row)
        had = task_workers(before['row']) if before is not None and _open(before['row']) else set()
        removed = self.release(uow, [entry for entry in entries if entry['agent_id'] in had - held], actor_id,
                               'No longer a recorded worker')
        present = {entry['agent_id'] for entry in entries if entry['task_created_at'] == row['created_at']}
        joined = [agent for agent in sorted(held - had - present) if enrolled_board(uow, agent)]
        for agent in joined:
            self.enter(uow, agent, ref, row['created_at'], actor_id, timestamp(self.clock))
        return {'added': len(joined), 'removed': removed}

    def task_membership(self, uow, agent_id, task_ref):
        row = uow.connection.execute(
            'SELECT * FROM attention_memberships WHERE agent_id=? AND task_project_id IS ? AND task_id=?',
            (agent_id, task_ref['project_id'], task_ref['id'])).fetchone()
        return dict(row) if row else None

    def counted_tasks(self, uow, agent_id):
        """The board's Tasks that call for a reminder, as {ref, task, mode}: ``normal`` for open work, ``reassess`` for
        parked work that no open Task blocks. Snoozed ones do not count. Runs inside write transactions, so only the
        stored rows are read. The items may be shared with other callers, who only read them."""
        basis = self._count_basis(uow)
        if basis is not None:
            tables, marker = basis
            position, known, until, at, counted = self._counts.get(agent_id) or (None,) * 5
            if (position is not None and known == marker and time.monotonic() - at < COUNT_SECONDS
                    and (until is None or timestamp(self.clock) < until)
                    and uow.database.assembly.change_publisher.unchanged_since(tables, position)):
                return [*counted]
        try:
            ctx = self.app.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)
        except DomainError:
            return []
        at = time.monotonic()
        counted, until = self._count(ctx, uow, agent_id)
        if basis is not None:
            self._counts[agent_id] = uow.feed_position, marker, until, at, counted
        return [*counted]

    def forget_count(self, agent_id):
        """The next count reads the store: a reminder is about to go out."""
        self._counts.pop(agent_id, None)

    def _count_basis(self, uow):
        """(the tables a count reads, the change marker of the role files), or None where no count may be kept or reused."""
        if getattr(uow, 'feed_position', None) is None:
            return None
        view = getattr(getattr(self.app.policy, 'agent_resolver', None), 'agentic_view', None)
        marker = view.change_marker() if view is not None else None
        tables = None if marker is None else count_tables(self.runtime.selection)
        return None if tables is None or uow.has_written(tables) else (tables, marker)

    def _count(self, ctx, uow, agent_id):
        """(the counted Tasks, the moment time alone changes them or None)."""
        rows = uow.connection.execute('SELECT * FROM attention_memberships WHERE agent_id=? ORDER BY created_at,id',
                                      (agent_id,)).fetchall()
        projects, found = {}, []  # Project id -> its Tasks by id; none when the agent may not read them.
        for row in rows:
            projects.setdefault(row['task_project_id'], []).append(row['task_id'])
        for project_id, ids in projects.items():
            projects[project_id] = {}
            try:
                selected, _ = self._authorized(ctx, project_id, 'tasks_get', uow)
                projects[project_id] = self._tasks(selected, _global(project_id), uow).get_many(ids)
            except DomainError as error:
                if error.code not in UNREADABLE:
                    raise
        if agent_id == configured_ordubashy(uow):
            for row in rows:
                task = projects[row['task_project_id']].get(row['task_id'])
                if task and not task.get('archived') and task.get('created_at') == row['task_created_at']:
                    found.append((_ref(row), task))
        projected = self.app.signoffs.sources.project_tasks(ctx, [task for _, task in found], uow)
        now, counted, parked = timestamp(self.clock), [], []
        changes = [task['snoozed_until'] for task in projected if (task.get('snoozed_until') or '') > now]
        if any(task['status'] in ('waiting', 'blocked') and (task.get('due') or '') > now[:10] for task in projected):
            changes.append((date.fromisoformat(now[:10]) + timedelta(days=1)).isoformat())
        until = min(changes, default=None)
        for (ref, _), task in zip(found, projected):
            awake = not (task.get('snoozed_until') or '') > now
            if awake and task['status'] in ('open', 'working'):
                counted.append({'ref': ref, 'task': task, 'mode': 'normal'})
            elif awake and task['status'] in ('waiting', 'blocked') and not (task.get('due') or '') > now[:10]:
                counted.append({'ref': ref, 'task': task, 'mode': 'reassess'})
                parked.append({'id': ref['id'], 'project_id': ref['project_id']})
        if not parked:
            return counted, until
        blocked = {tuple(row) for row in uow.connection.execute(
            'SELECT DISTINCT r.project_id,r.from_id FROM relationships r JOIN tasks b '
            'ON b.project_id IS r.project_id AND b.id=r.to_id JOIN json_each(?) p '
            "ON json_extract(p.value,'$.id')=r.from_id AND json_extract(p.value,'$.project_id') IS r.project_id "
            "WHERE r.from_type='task' AND r.to_type='task' AND r.role='blocked_by' "
            "AND b.archived=0 AND b.status NOT IN ('done','cancelled')", (json.dumps(parked),))}
        return [item for item in counted if item['mode'] == 'normal'
                or (item['ref']['project_id'], item['ref']['id']) not in blocked], until

    def board_mode(self, uow, agent_id):
        return board_mode_of(self.counted_tasks(uow, agent_id))

    def reminder_eligible(self, uow, agent_id, *, consumer_id, binding_generation, focus_generation, kind):
        try:
            if not enrolled_board(uow, agent_id):
                return False
            row = uow.connection.execute('SELECT * FROM native_session_owners WHERE agent_id=?',
                                         (agent_id,)).fetchone()
            if (not row or (row['consumer_id'], row['generation']) != (consumer_id, binding_generation)
                    or row['desired_state'] in ('paused', 'stopped')):
                return False
            binding = json.loads(row['binding_json'])
            registration_id = binding.get('registration_id')
            registration = uow.repository('machine_registrations').get(registration_id) if registration_id else None
            if (not registration or registration['principal_id'] != agent_id
                    or [binding.get(key) for key in ('agent_id', 'session_id', 'workspace')]
                    != [agent_id, consumer_id, registration['workspace']]):
                return False
            ctx = self.inbox.context(self.inbox.resolver.runtime_context(Principal(agent_id, 'agent')), uow)
            ctx = replace(ctx, inbox_session_id=consumer_id, inbox_generation=binding_generation,
                          session_registration_id=registration_id)
            self.inbox.session_owner(ctx, consumer_id, uow)
            if any(self.app.policy.resolve(ctx, self.app.registry.get(name), (), uow).mode != 'allow'
                   for name in ('attention_get', 'inbox_list')):
                return False
            return (kind in ('board_normal', 'board_reassess')
                    and self.state(uow, agent_id)['focus_generation'] == focus_generation
                    and 'board_' + self.board_mode(uow, agent_id) == kind)
        except DomainError:
            return False

    @staticmethod
    def task_summary(task, uow, people=None):
        from qorqut_operations.tasks.types import attributes
        typed = attributes(task)
        optional = ('work_status', 'input_requests', 'input_needed', 'input_version', 'input_request_missing')
        return {**{key: task[key] for key in ('id', 'project_id', 'title', 'status', 'revision', 'created_at',
                                              'parent_id')},
                'archived': bool(task.get('archived')), **{key: task[key] for key in optional if key in task},
                **{key: typed[key] for key in ('task_type', 'customer_kind', 'customer_state')},
                **project_workers(uow, task, people)}

    def read(self, ctx, args, uow, *, notes=True):
        ctx, agent = self.context(ctx, args, uow)
        revision, items = self.state(uow, agent)['revision'], []
        for row in uow.connection.execute('SELECT * FROM attention_memberships WHERE agent_id=?', (agent,)).fetchall():
            ref = _ref(row)
            try:
                task = self.board_task(ctx, agent, ref, uow, lifecycle_only=True)
            except DomainError as error:
                if error.code not in UNREADABLE:
                    raise
                continue
            if task.get('created_at') == row['task_created_at']:
                items.append({'membership_id': row['id'], 'membership_revision': row['revision'], 'task_ref': ref,
                              'task': task, 'added_at': row['created_at']})
        if items:
            projected = self.app.signoffs.sources.project_tasks(ctx, [item['task'] for item in items], uow)
            for item, task in zip(items, projected):
                item['task'] = task

        def ordering(item):
            status = item['task'].get('status')
            rank = STATUS_ORDER.index(status) if status in STATUS_ORDER else len(STATUS_ORDER)
            # Inverted characters put the latest completion first.
            completed = item['task'].get('latest_completed_at') or '' if status == 'done' else ''
            return (rank, ''.join(chr(127 - ord(char)) for char in completed) or '\x7f', item['added_at'],
                    item['membership_id'])

        selected, cursor = page(items, args, None, 'attention_get:' + agent, key=ordering, reverse=False)
        if args.get('projection', 'detail') == 'summary':
            people = People(uow) if selected else None
            for item in selected:
                item['task'] = self.task_summary(item['task'], uow, people)
        else:
            for item in selected:
                item['task'] = self.board_task(ctx, agent, item['task_ref'], uow, notes=notes)
        return {'agent_id': agent, 'owner_id': uow.repository('installation').get('service')['owner_principal_id'],
                'revision': revision, 'items': selected, 'next_cursor': cursor,
                **({} if args.get('cursor') else self.open_work(uow, agent))}

    def open_work(self, uow, coordinator):
        """The open work that the coordinator does not hold, longest untouched first: held by others, or by nobody."""
        names = dict(tuple(row) for row in uow.connection.execute('SELECT id,display_name FROM principals'))
        people = People(uow)
        held, unowned = [], []
        for row in uow.connection.execute(OPEN_WORK):
            workers = json.loads(row['worker_ids_json'] or '[]')
            if coordinator in workers:
                continue
            typed = json.loads(row['fields_json'] or '{}').get('$task') or {}
            entry = {'task_ref': {'type': 'task', 'id': row['id'], 'project_id': row['project_id']},
                     **{key: row[key] for key in ('title', 'status', 'updated_at', 'due', 'snoozed_until')},
                     **{key: typed.get(key, '') for key in ('status_line', 'next_step')}}
            if workers:
                held.append({**entry, 'workers': [people.marked(worker, names.get(worker, '')) for worker in workers]})
            else:
                unowned.append(entry)
        return {key: {'count': len(tasks), 'tasks': tasks[:OPEN_WORK_LIMIT]}
                for key, tasks in (('held_by_others', held), ('unowned', unowned))}

    def team(self, uow, coordinator, now):
        """Always empty: the reminder text still has a place for it."""
        return {'available': [], 'stalled': [], 'stalled_count': 0, 'blocked': [], 'blocked_count': 0}

    def prepare(self, op, ctx, args, uow):
        self.validate(op, ctx, args, uow)
        return PlanBuilder(ctx, op, args, 'Update Todo', namespace='global', affected_scope={'kind': 'global'}).build()

    def validate(self, op, ctx, args, uow):
        ctx, agent = self.context(ctx, args, uow)
        if op.startswith('todo_'):
            self.alias_authorize(ctx, op, uow)
        state = self.state(uow, agent)
        if args.get('expected_revision', state['revision']) != state['revision']:
            raise DomainError('revision_conflict', 'Todo changed; reread it', current_revision=state['revision'])
        if op.endswith('_add'):
            task = self.board_task(ctx, agent, args['task'], uow, notes=False)
            if task.get('archived'):
                raise DomainError('validation_error', 'Todo requires an unarchived work item')
            if task.get('closed') and not self.task_membership(uow, agent, args['task']):
                raise DomainError('validation_error', 'A done or cancelled Task is not work to do; reopen it before '
                                  'adding it to Todo')
        if op.endswith('_remove'):
            row = uow.connection.execute('SELECT * FROM attention_memberships WHERE id=? AND agent_id=?',
                                         (args['membership_id'], agent)).fetchone()
            if not row:
                raise DomainError('not_found', 'Membership is unavailable')
            if row['revision'] != args['expected_membership_revision']:
                raise DomainError('revision_conflict', 'Membership changed; reread it',
                                  current_revision=row['revision'])
            task = self.board_task(ctx, agent, _ref(row), uow, lifecycle_only=True)
            if task['created_at'] != row['task_created_at']:
                raise DomainError('not_found', 'Task is unavailable')
            status = self.app.signoffs.sources.project_tasks(ctx, [task], uow)[0]['status']
            if (ctx.principal_kind == 'agent' and status in ('blocked', 'needs_input', 'done')
                    and (args.get('owner_requested') is not True or not args.get('rationale', '').strip())):
                raise DomainError('forbidden', status.replace('_', ' ').capitalize()
                                  + ' removal requires an owner instruction and rationale (owner_requested: true)')
        return ctx, agent, state

    def _render(self, name):
        return self.runtime.resolver.require_agentic_view().runtime_instructions().render(name)

    def task_update_hint(self, ctx, args, operation):
        if ctx.principal_kind != 'agent':
            return None
        status = (args.get('status', 'done') if operation == 'tasks_complete'
                  else args.get('changes', {}).get('status'))
        if status == 'waiting':
            return 'Waiting is for an external party. Otherwise, check state and Workers.'
        if status == 'needs_input':
            return ('Create an owner_only Signoff with source pointing to the Task, or link the existing approval with '
                    'signoffs_source_link. Needs input is derived; reassess the work after the response.')
        if status != 'working':
            return None
        with self.runtime.database.read() as uow:
            if not enrolled_board(uow, ctx.principal_id):
                return None
        return self._render('attention-board-transition')

    def mutation_hint(self, ctx, args, operation):
        """Advice after a committed add; it is no part of the write or its receipt."""
        if ctx.principal_kind != 'agent' or operation not in ('attention_add', 'todo_add'):
            return None
        with self.runtime.database.read() as uow:
            current, agent = self.context(ctx, args, uow)
            unowned = not self.board_task(current, agent, args['task'], uow, notes=False).get('worker_ids')
        return self._render('attention-board-transition') + (self._render('attention-next-actor') if unowned else '')

    def add_result(self, agent, ref, uow):
        entry = self.task_membership(uow, agent, ref)
        return {'agent_id': agent, 'membership_id': entry['id'], 'membership_revision': entry['revision'], 'task': ref,
                'revision': self.state(uow, agent)['revision']}

    def apply(self, ctx, plan, uow):
        args, op = plain(plan.arguments), plan.operation_name
        ctx, agent, _ = self.validate(op, ctx, args, uow)
        now = timestamp(self.clock)

        def announce(ref, task, done):
            emit_event(uow, project_id=ref['project_id'], source_type='tasks', source_id=ref['id'],
                       source_revision=task['revision'], actor_id=ctx.principal_id, required={agent},
                       event_type='attention_' + done.lower(),
                       summary=f"{done} {'to' if done == 'Added' else 'from'} Attention board")

        if op.endswith('_add'):
            ref = args['task']
            task = self.board_task(ctx, agent, ref, uow, notes=False)
            workers = task.get('worker_ids', ())
            # The entry follows from recording the agent as a worker, and the Task's own event tells the agent.
            if not self.task_membership(uow, agent, ref) and agent not in workers:
                self.write_task(ctx, uow, ref, task['revision'], {'worker_ids': [*workers, agent]})
            if not self.task_membership(uow, agent, ref):
                self.enter(uow, agent, ref, task['created_at'], ctx.principal_id, now)
                announce(ref, task, 'Added')
            return self.add_result(agent, ref, uow)
        if op.endswith('_remove'):
            row = uow.connection.execute('SELECT * FROM attention_memberships WHERE id=?',
                                         (args['membership_id'],)).fetchone()
            ref = _ref(row)
            task = self.board_task(ctx, agent, ref, uow, lifecycle_only=True)
            self._leave(uow, row, ctx.principal_id, now, owner_requested=args.get('owner_requested', False),
                        rationale=args.get('rationale', ''))
            announce(ref, task, 'Removed')
            workers = task_workers(task)
            if agent in workers and _open(task):
                self.write_task(ctx, uow, ref, task['revision'], {'worker_ids': sorted(workers - {agent})})
            return {'agent_id': agent, 'membership_id': args['membership_id'], 'removed': True,
                    'revision': self.state(uow, agent)['revision']}
        raise ValueError('Unknown Todo mutation')


def register_attention(runtime):
    existing = getattr(runtime.application, 'ordubashy_attention', None)
    return Attention(runtime).register() if existing is None else existing
