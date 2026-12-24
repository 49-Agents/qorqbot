"""Shared Todo boards for the configured Ordubashy.

A board is not a second record of who does what. The Task says that: its recorded workers. A board entry exists for
each recorded worker that keeps a board, for as long as the Task is open and not archived, and it is written by
``follow_task`` in the same transaction as the Task write that changed the workers or the state. Adding a Task to a
board records the board's agent as a worker of the Task; removing it takes the agent off the Task.
"""


from qorqut_agentic.behavior.tool_help import text as instruction_text
from dataclasses import replace
import json

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, page, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, InvocationOptions, Principal, new_id, plain
from qorqut_operations.discussion import emit_event
from qorqut_operations.records.references import KINDS, Ref, References
from qorqut_operations.signoffs.lookup import reference_kind
from qorqut_operations.tasks.workers import People, project_workers
from qorqut.management.identity import configured_ordubashy, is_active_installation_owner

ID = {'type': 'string', 'minLength': 1, 'maxLength': 200}
TASK = schema({'type': {'const': 'task'}, 'id': ID, 'project_id': {'type': ['string', 'null']}}, ('type', 'id'))
REV = {'type': 'integer', 'minimum': 0}
OPEN_WORK_LIMIT = 50
STALLED_LIMIT = 10
OPEN_WORK = ("SELECT t.project_id,t.id,t.title,t.status,t.created_at,t.updated_at,t.due,t.snoozed_until,t.worker_ids_json,"
             "t.fields_json "
             "FROM tasks t WHERE t.archived=0 AND t.status NOT IN ('done','cancelled') "
             "AND coalesce(json_extract(t.fields_json,'$.\"$task\".task_type'),'task')='task' "
             "AND NOT EXISTS (SELECT 1 FROM projects b WHERE b.id=t.project_id AND b.archived_at IS NOT NULL) "
             "AND NOT EXISTS (SELECT 1 FROM crm_entries e WHERE e.record_task_id=t.id AND e.record_project_id IS t.project_id "
             "AND e.removed=0) ORDER BY t.updated_at, t.id")
CLOCK_FIELDS = frozenset({'board_mode', 'board_due_at', 'last_agent_activity_at', 'last_owner_message_at', 'reminder_sequence'})
# ``project_archived``: a Task in an archived project is retained but is not current work, so it is left out like
# any other Task the agent can no longer read instead of failing the whole read.
UNREADABLE = frozenset({'forbidden', 'policy_denied', 'invalid_policy', 'not_found', 'operation_unavailable',
                        'project_archived'})


def board_agent(uow, agent_id):
    """Only the configured Ordubashy keeps a Todo board."""
    return bool(agent_id and agent_id == configured_ordubashy(uow))


def enrolled_board(uow, agent_id):
    return board_agent(uow, agent_id)


def enrolled_boards(uow):
    coordinator = configured_ordubashy(uow)
    return [coordinator] if coordinator else []


def acts_on(task, agent_id, coordinator):
    return agent_id == coordinator


def task_workers(row):
    """The recorded workers of a stored Task row, whichever way the row was read."""
    value = row.get('worker_ids_json') or []
    return set(json.loads(value) if isinstance(value, str) else value)


def on_boards(row):
    """A Task that belongs on its workers' boards: open and not archived."""
    return row['status'] not in ('done', 'cancelled') and not row.get('archived')


def task_recipients(uow, project_id, task, actor_id):
    """Current board membership is a routing reason, never a source grant."""
    rows = uow.connection.execute(
        'SELECT DISTINCT agent_id FROM attention_memberships WHERE task_project_id IS ? AND task_id=? AND task_created_at=?',
        (project_id, task['id'], task['created_at']))
    return {row[0] for row in rows if row[0] != actor_id and board_agent(uow, row[0])}


class Attention:
    def __init__(self, runtime):
        self.runtime, self.app = runtime, runtime.application
        self.inbox = runtime.focus.inbox
        self.clock = getattr(self.inbox, 'clock', utc_clock)

    def register(self):
        common = dict(supports_signoff=False, scope_kinds=frozenset({'global'}),
                      global_capability='read_global_context', resolve_namespace=lambda c, a: 'global')
        shared = {'scope': {'const': 'global'}, 'agent_id': ID}
        self.app.registry.register(OperationDescriptor('attention_get', schema({**shared,
            'projection': {'enum': ['detail', 'summary'],
                'description': instruction_text('attention-detail-includes-full-tasks-summary-returns-board-rows')},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'cursor': {'type': 'string', 'maxLength': 2000}}),
            **common, effect_kind='read', read=lambda c,a,o,u: self.read(c,a,u)))
        ops = {
            'attention_add': ({'task': TASK, 'expected_revision': REV}, ('task',)),
            'attention_remove': ({'membership_id': ID, 'expected_membership_revision': REV,
                'owner_requested': {'type': 'boolean'}, 'rationale': {'type': 'string', 'maxLength': 4000}}, ('membership_id', 'expected_membership_revision')),
        }
        references = {'attention_add': (Ref(('task',), kind='task'),)}
        kinds = {**KINDS, 'signoff': reference_kind(self.app.signoffs)}
        for name, (fields, required) in ops.items():
            self.app.registry.register(OperationDescriptor(name, schema({**shared, **fields}, required), **common,
                complete_references=References(*references[name], kinds=kinds) if name in references else None,
                prepare=lambda c,a,o,u,op=name:self.prepare(op,c,a,u), apply=self.apply))
        # Same records and policy checks under the current product vocabulary.
        # Keep the old operations for saved clients and policy overrides.
        for name in ('get', 'add', 'remove'):
            original = self.app.registry.get('attention_' + name)
            self.app.registry.register(replace(original, name='todo_' + name,
                read=(lambda c,a,o,u:self.read_alias(c,a,o,u)) if name == 'get' else None,
                prepare=None if name == 'get' else lambda c,a,o,u,op='todo_'+name:self.prepare(op,c,a,u)))
        self.app.ordubashy_attention = self
        return self

    def alias_authorize(self, ctx, operation, uow):
        self.app.authorize(ctx, self.app.registry.get(operation.replace('todo_', 'attention_', 1)), (), uow, namespace='global')

    def read_alias(self, ctx, args, options, uow):
        self.alias_authorize(ctx, 'todo_get', uow)
        return self.read(ctx, args, uow)

    def context(self, ctx, args, uow):
        """The acting principal and the board this invocation selects; the actor is never assumed to be its target."""
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        agent = self.board_target(ctx, args, uow)
        if ctx.principal_kind == 'agent':
            owner = self.inbox.session_owner(ctx, ctx.inbox_session_id, uow)
            if not ctx.session_registration_id or json.loads(owner['binding_json']).get('registration_id') != ctx.session_registration_id:
                raise DomainError('inbox_generation_stale', 'Native registration does not match the current binding')
        return ctx, agent

    def board_target(self, ctx, args, uow):
        """Resolve the configured Ordubashy's board for him or the owner."""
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
        """The board agent's own invocation context when a manager acts on another agent's board."""
        if ctx.principal_kind == 'agent' and ctx.principal_id == agent:
            return ctx
        return self.app.policy.context_for(agent, project_id=None, review_project_id=None, uow=uow)

    def board_task(self, ctx, agent, ref, uow, **options):
        """Read one Task under the caller's authority and, for another board, the board agent's authority too."""
        task = self.task(ctx, ref, uow, **options)
        if not (ctx.principal_kind == 'agent' and ctx.principal_id == agent):
            self.task(self.board_context(ctx, agent, uow), ref, uow, lifecycle_only=True)
        return task

    def state(self, uow, agent_id):
        row = uow.connection.execute('SELECT agent_id,revision,focus_generation,last_agent_activity_at,'
            'last_owner_message_at,board_mode,board_due_at,reminder_sequence,updated_at,board_reminded_key '
            'FROM agent_attention WHERE agent_id=?', (agent_id,)).fetchone()
        return dict(row) if row else {'agent_id': agent_id, 'revision': 0, 'focus_generation': 0,
            'last_agent_activity_at': None, 'last_owner_message_at': None, 'board_mode': 'empty',
            'board_due_at': None, 'reminder_sequence': 0, 'updated_at': None, 'board_reminded_key': None}

    def ensure(self, uow, agent):
        uow.connection.execute('INSERT OR IGNORE INTO agent_attention(agent_id,updated_at) VALUES(?,?)', (agent, timestamp(self.clock)))

    def update_clock(self, uow, agent_id, changes):
        if set(changes) - CLOCK_FIELDS: raise ValueError('Unknown attention clock field')
        if not changes: return
        self.ensure(uow, agent_id)
        # Timer passes and every hook claim recompute these clocks and usually arrive at the stored values. Writing
        # them again changes nothing a reader can see, but it dirties a page, so an otherwise idle write unit pays a
        # synchronous commit while holding the writer and is published as a change. Only a real difference is written.
        stored = uow.connection.execute('SELECT '+','.join(changes)+' FROM agent_attention WHERE agent_id=?', (agent_id,)).fetchone()
        if stored is not None and all(type(kept) is type(value) and kept == value for kept, value in zip(stored, changes.values())):
            return
        uow.connection.execute('UPDATE agent_attention SET '+','.join(k+'=?' for k in changes)+' WHERE agent_id=?', [*changes.values(), agent_id])

    def membership_event(self, uow, agent, membership_id, ref, created_at, actor, kind, now, *, owner_requested=False, rationale=''):
        uow.connection.execute('INSERT INTO attention_membership_events(id,agent_id,membership_id,task_project_id,task_id,task_created_at,actor_id,event_type,owner_requested,rationale,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (new_id(), agent, membership_id, ref['project_id'], ref['id'], created_at, actor, kind, int(owner_requested), rationale, now))

    def release_project(self, uow, project_id, actor_id):
        """Take an archived project's Tasks off every Todo board; returns how many entries were removed.

        Runs inside the approved archive's own write. Each entry leaves the history record an ordinary removal does.
        No inbox event is sent, because an archived project is not current work. The Tasks are retained; restoring the
        project does not re-add them."""
        rows = uow.connection.execute('SELECT * FROM attention_memberships WHERE task_project_id=? ORDER BY agent_id,id',
                                      (project_id,)).fetchall()
        return self.release(uow, rows, actor_id, 'Project archived')

    def follow_task(self, uow, before, after, actor_id):
        """Bring the boards in step with one Task write, inside it; returns how many entries were added and removed.

        ``before`` and ``after`` are the Task's stored state around the write (``before`` is None for a new Task). A Task
        that is closed or archived keeps no entry on any board. Otherwise an agent that stopped being a recorded worker
        loses its entry and one that became a worker gains one, if it keeps a board. Only what this write changed is
        acted on, so an entry made before boards followed the Task stays until the Task's workers next change. The agents
        concerned are told by the Task's own event, which is addressed before this runs."""
        row = after['row']
        ref = {'type': 'task', 'id': row['id'], 'project_id': row['project_id']}
        held = task_workers(row) if on_boards(row) else set()
        had = task_workers(before['row']) if before is not None and on_boards(before['row']) else set()
        entries = [dict(entry) for entry in uow.connection.execute(
            'SELECT * FROM attention_memberships WHERE task_project_id IS ? AND task_id=? ORDER BY agent_id,id',
            (ref['project_id'], ref['id']))]
        if not on_boards(row):
            removed = self.release(uow, entries, actor_id, 'Task archived' if row.get('archived') else 'Task closed')
        else:
            removed = self.release(uow, [entry for entry in entries if entry['agent_id'] in had - held], actor_id,
                                   'No longer a recorded worker')
        present = {entry['agent_id'] for entry in entries if entry['task_created_at'] == row['created_at']}
        added = 0
        for agent in sorted(held - had - present):
            if board_agent(uow, agent):
                self.enter(uow, agent, ref, row['created_at'], actor_id, timestamp(self.clock))
                added += 1
        return {'added': added, 'removed': removed}

    def enter(self, uow, agent, ref, created_at, actor_id, now):
        """Write one board entry with its history record; returns the entry id."""
        self.ensure(uow, agent)
        membership_id = new_id()
        uow.connection.execute('INSERT INTO attention_memberships(id,agent_id,task_project_id,task_id,task_created_at,created_at) '
                               'VALUES(?,?,?,?,?,?)', (membership_id, agent, ref['project_id'], ref['id'], created_at, now))
        self.membership_event(uow, agent, membership_id, ref, created_at, actor_id, 'added', now)
        uow.connection.execute('UPDATE agent_attention SET revision=revision+1,updated_at=? WHERE agent_id=?', (now, agent))
        return membership_id

    def write_task(self, ctx, uow, ref, revision, changes):
        """One Task write made for a board operation, through the Task engine: its rules, thread entry, event and the
        board entries that follow from it are the engine's, exactly as for ``tasks_update``."""
        selected = self.app.current_context(replace(ctx, project_id=ref['project_id'], review_project_id=ref['project_id']), uow)
        arguments = {'task_id': ref['id'], 'changes': changes, **({'scope': 'global'} if ref['project_id'] is None else {})}
        descriptor = self.app.registry.get('tasks_update')
        if ref['project_id'] is not None: descriptor = replace(descriptor, global_capability=None)
        self.app.authorize(selected, descriptor, (), uow, namespace='project:'+ref['project_id'] if ref['project_id'] else 'global')
        plan = descriptor.prepare(selected, arguments, InvocationOptions(expected_revision=revision), uow)
        return descriptor.apply(selected, plan, uow)['task']

    def release(self, uow, rows, actor_id, rationale):
        """Remove board entries as an ordinary removal does: write the matching history record."""
        now = timestamp(self.clock)
        for row in rows:
            agent = row['agent_id']
            ref = {'type': 'task', 'id': row['task_id'], 'project_id': row['task_project_id']}
            self.membership_event(uow, agent, row['id'], ref, row['task_created_at'], actor_id, 'removed', now,
                                  rationale=rationale)
            uow.connection.execute('DELETE FROM attention_memberships WHERE id=?', (row['id'],))
            uow.connection.execute('UPDATE agent_attention SET revision=revision+1,updated_at=? WHERE agent_id=?', (now, agent))
        return len(rows)

    def task_membership(self, uow, agent_id, task_ref):
        row = uow.connection.execute('SELECT * FROM attention_memberships WHERE agent_id=? AND task_project_id IS ? AND task_id=?',
            (agent_id, task_ref['project_id'], task_ref['id'])).fetchone()
        return dict(row) if row else None

    def task(self, ctx, ref, uow, *, lifecycle_only=False, notes=True):
        # Board callers use board_task to check both actor and target. A plain
        # source read must not implicitly add a third principal's permissions.
        selected = self.app.current_context(replace(ctx, project_id=ref['project_id'], review_project_id=ref['project_id']), uow)
        descriptor = self.app.registry.get('tasks_get')
        if ref['project_id'] is not None: descriptor = replace(descriptor, global_capability=None)
        self.app.authorize(selected, descriptor, (), uow, namespace='project:'+ref['project_id'] if ref['project_id'] else 'global')
        args = {'task_id': ref['id'], **({'scope': 'global'} if ref['project_id'] is None else {}), **({} if notes else {'notes_limit': 0})}
        if lifecycle_only:
            from qorqut_operations.tasks.scope import task_context
            selected = task_context(selected, args, uow)
            task = uow.repository('tasks', project_id=selected.project_id).get(ref['id'])
            if task is None:
                raise DomainError('not_found', 'Task is unavailable')
            return task
        return descriptor.read(selected, args, InvocationOptions(), uow)['task']

    def counted_tasks(self, uow, agent_id):
        # Timer checks run inside write transactions. Do not hydrate task threads,
        # relationships and worker projections just to inspect lifecycle state.
        from qorqut_operations.tasks.scope import task_context
        try: ctx = self.app.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)
        except DomainError: return []
        scopes = {}
        tasks, references = [], []
        coordinator = configured_ordubashy(uow)
        for row in uow.connection.execute('SELECT * FROM attention_memberships WHERE agent_id=? ORDER BY created_at,id', (agent_id,)):
            project_id = row['task_project_id']
            try:
                if project_id not in scopes:
                    scopes[project_id] = None
                    selected = self.app.current_context(replace(ctx, project_id=project_id, review_project_id=project_id), uow)
                    descriptor = self.app.registry.get('tasks_get')
                    if project_id is not None: descriptor = replace(descriptor, global_capability=None)
                    self.app.authorize(selected, descriptor, (), uow, namespace='project:'+project_id if project_id else 'global')
                    selected = task_context(selected, {'scope': 'global'} if project_id is None else {}, uow)
                    scopes[project_id] = uow.repository('tasks', project_id=selected.project_id)
                repository = scopes[project_id]
                if repository is None:
                    continue
                task = repository.get(row['task_id'])
                if (task and not task.get('archived') and task.get('created_at') == row['task_created_at']
                        and acts_on(task, agent_id, coordinator)):
                    tasks.append(task)
                    references.append({'type': 'task', 'id': row['task_id'], 'project_id': project_id})
            except DomainError as error:
                if error.code not in UNREADABLE: raise
        projected = self.app.signoffs.sources.project_tasks(ctx, tasks, uow)
        now = timestamp(self.clock)
        parked = [(ref, task) for ref, task in zip(references, projected)
                  if task['status'] in ('waiting', 'blocked') and not (task.get('snoozed_until') or '') > now
                  and not (task.get('due') or '') > now[:10]]
        parked_keys = {(ref['project_id'], ref['id']) for ref, _ in parked}
        blocked = set()
        if parked:
            wanted = json.dumps([{'id': ref['id'], 'project_id': ref['project_id']} for ref, _ in parked])
            blocked = {(row[0], row[1]) for row in uow.connection.execute(
                "SELECT DISTINCT r.project_id,r.from_id FROM relationships r JOIN tasks b "
                "ON b.project_id IS r.project_id AND b.id=r.to_id JOIN json_each(?) p "
                "ON json_extract(p.value,'$.id')=r.from_id AND json_extract(p.value,'$.project_id') IS r.project_id "
                "WHERE r.from_type='task' AND r.to_type='task' AND r.role='blocked_by' "
                "AND b.archived=0 AND b.status NOT IN ('done','cancelled')", (wanted,))}
        parked_keys -= blocked
        counted = []
        for ref, task in zip(references, projected):
            if task['status'] in ('open', 'working') and not (task.get('snoozed_until') or '') > now:
                counted.append({'ref': ref, 'task': task, 'mode': 'normal'})
            elif (ref['project_id'], ref['id']) in parked_keys:
                counted.append({'ref': ref, 'task': task, 'mode': 'reassess'})
        return counted

    def board_mode(self, uow, agent_id):
        counted = self.counted_tasks(uow, agent_id)
        if any(item['mode'] == 'normal' for item in counted):
            return 'normal'
        return 'reassess' if counted else 'empty'

    def reminder_eligible(self, uow, agent_id, *, consumer_id, binding_generation, focus_generation, kind):
        """Recheck current identity, binding and source authority before delivery."""
        try:
            if not enrolled_board(uow, agent_id): return False
            row = uow.connection.execute('SELECT * FROM native_session_owners WHERE agent_id=?', (agent_id,)).fetchone()
            if not row or row['consumer_id'] != consumer_id or row['generation'] != binding_generation or row['desired_state'] in ('paused','stopped'): return False
            binding = json.loads(row['binding_json'])
            registration_id = binding.get('registration_id')
            registration = uow.repository('machine_registrations').get(registration_id) if registration_id else None
            if (not registration or registration['principal_id'] != agent_id or binding.get('agent_id') != agent_id
                    or binding.get('session_id') != consumer_id or binding.get('workspace') != registration['workspace']): return False
            ctx = self.inbox.context(self.inbox.resolver.runtime_context(Principal(agent_id, 'agent')), uow)
            ctx = replace(ctx, inbox_session_id=consumer_id, inbox_generation=binding_generation, session_registration_id=registration_id)
            self.inbox.session_owner(ctx, consumer_id, uow)
            for operation in ('attention_get', 'inbox_list'):
                if self.app.policy.resolve(ctx, self.app.registry.get(operation), (), uow).mode != 'allow': return False
            state = self.state(uow, agent_id)
            return (kind in ('board_normal', 'board_reassess')
                    and state['focus_generation'] == focus_generation
                    and self.board_mode(uow, agent_id) == kind.removeprefix('board_'))
        except DomainError:
            return False

    @staticmethod
    def task_summary(task, uow, people=None):
        # Share the Task's type/worker projections; opening the row still reads
        # its full record. Histories, relationship graphs and long authored
        # fields are not needed to render or change a board row's state.
        from qorqut_operations.tasks.types import attributes
        typed = attributes(task)
        return {**{key: task[key] for key in ('id', 'project_id', 'title', 'status', 'revision', 'created_at', 'parent_id')},
            'archived': bool(task.get('archived')),
            **{key: task[key] for key in ('work_status', 'input_requests', 'input_needed', 'input_version', 'input_request_missing') if key in task},
            **{key: typed[key] for key in ('task_type', 'customer_kind', 'customer_state')},
            **project_workers(uow, task, people)}

    def read(self, ctx, args, uow, *, notes=True):
        ctx, agent = self.context(ctx, args, uow)
        state = self.state(uow, agent)
        projection = args.get('projection', 'detail')
        items = []
        for row in uow.connection.execute('SELECT * FROM attention_memberships WHERE agent_id=?', (agent,)):
            ref = {'type':'task','id':row['task_id'],'project_id':row['task_project_id']}
            try:
                # Ordering and membership checks need lifecycle fields, not
                # every Task's notes, related records and worker projections.
                task = self.board_task(ctx, agent, ref, uow, lifecycle_only=True)
                if task.get('created_at') != row['task_created_at']: continue
            except DomainError as error:
                if error.code not in UNREADABLE: raise
                continue
            items.append({'membership_id':row['id'], 'membership_revision':row['revision'], 'task_ref':ref, 'task':task, 'added_at':row['created_at']})
        if items:
            projected = self.app.signoffs.sources.project_tasks(ctx, [item['task'] for item in items], uow)
            for item, task in zip(items, projected):
                item['task'] = task
        def ordering(item):
            task = item['task']
            status = task.get('status')
            rank = {'blocked':0,'needs_input':1,'working':2,'open':3,'waiting':4,'done':5,'cancelled':6}.get(status, 7)
            completed = task.get('latest_completed_at') or '' if status == 'done' else ''
            # Fixed-width UTC timestamps sort in reverse through their inverted character values.
            inverted = ''.join(chr(127-ord(char)) for char in completed) if completed else '\x7f'
            # Within one state a Task keeps its place by date.
            return (rank, inverted, item['added_at'], item['membership_id'])
        selected, next_cursor = page(items, args, None, 'attention_get:'+agent, key=ordering, reverse=False)
        # Existing callers retain full Tasks. The board opts into compact rows.
        people = People(uow) if projection == 'summary' and selected else None
        for item in selected:
            item['task'] = (self.task_summary(item['task'], uow, people) if projection == 'summary'
                            else self.board_task(ctx, agent, item['task_ref'], uow, notes=notes))
        installation = uow.repository('installation').get('service')
        return {'agent_id':agent, 'owner_id':installation['owner_principal_id'], 'revision':state['revision'],
            'items':selected, 'next_cursor':next_cursor,
            **(self.open_work(uow, agent) if not args.get('cursor') and agent == configured_ordubashy(uow) else {})}

    def open_work(self, uow, coordinator):
        """The open work the coordinator answers for and does not hold itself, read from the Tasks.

        ``held_by_others``: open work Tasks whose recorded workers do not include the coordinator. ``unowned``: open work
        Tasks with no recorded worker at all, which nobody will pick up until one is recorded. Each lists the Tasks
        longest untouched first, up to ``OPEN_WORK_LIMIT``, with the full count. Rows of a CRM table and Tasks of an
        archived project are records, not work, and are left out."""
        names = {row[0]: row[1] for row in uow.connection.execute('SELECT id, display_name FROM principals')}
        held, unowned = [], []
        for row in uow.connection.execute(OPEN_WORK):
            workers = json.loads(row['worker_ids_json'] or '[]')
            if coordinator in workers:
                continue
            typed = (json.loads(row['fields_json'] or '{}').get('$task') or {})
            entry = {'task_ref': {'type': 'task', 'id': row['id'], 'project_id': row['project_id']}, 'title': row['title'],
                     'status': row['status'], 'updated_at': row['updated_at'], 'due': row['due'],
                     'snoozed_until': row['snoozed_until'], 'status_line': typed.get('status_line', ''),
                     'next_step': typed.get('next_step', '')}
            if workers:
                held.append({**entry, 'workers': [names.get(worker, '') for worker in workers]})
            else:
                unowned.append(entry)
        return {'held_by_others': {'count': len(held), 'tasks': held[:OPEN_WORK_LIMIT]},
                'unowned': {'count': len(unowned), 'tasks': unowned[:OPEN_WORK_LIMIT]}}

    def team(self, uow, coordinator, now):
        """Empty oversight team summary (Task-plan review reminders were removed)."""
        return {'available': [], 'stalled': [], 'stalled_count': 0, 'blocked': [], 'blocked_count': 0}

    def prepare(self, op, ctx, args, uow):
        self.validate(op, ctx, args, uow)
        return PlanBuilder(ctx, op, args, 'Update Todo', namespace='global', affected_scope={'kind':'global'}).build()

    def validate(self, op, ctx, args, uow):
        ctx, agent = self.context(ctx, args, uow)
        if op.startswith('todo_'):
            self.alias_authorize(ctx, op, uow)
            op = op.replace('todo_', 'attention_', 1)
        state = self.state(uow, agent)
        if 'expected_revision' in args and args['expected_revision'] != state['revision']:
            raise DomainError('revision_conflict', 'Todo changed; reread it', current_revision=state['revision'])
        if op == 'attention_add':
            task = self.board_task(ctx, agent, args['task'], uow, notes=False)
            if task.get('archived'):
                raise DomainError('validation_error', 'Todo requires an unarchived work item')
            if task.get('closed') and not self.task_membership(uow, agent, args['task']):
                raise DomainError('validation_error', 'A done or cancelled Task is not work to do; reopen it before adding it to Todo')
        if op == 'attention_remove':
            row = uow.connection.execute('SELECT * FROM attention_memberships WHERE id=? AND agent_id=?', (args['membership_id'],agent)).fetchone()
            if not row: raise DomainError('not_found', 'Membership is unavailable')
            if row['revision'] != args['expected_membership_revision']: raise DomainError('revision_conflict', 'Membership changed; reread it', current_revision=row['revision'])
            ref = {'type':'task','id':row['task_id'],'project_id':row['task_project_id']}
            task = self.board_task(ctx, agent, ref, uow, lifecycle_only=True)
            if task['created_at'] != row['task_created_at']: raise DomainError('not_found', 'Task is unavailable')
            task = self.app.signoffs.sources.project_tasks(ctx, [task], uow)[0]
            if ctx.principal_kind == 'agent' and task['status'] in ('blocked','needs_input','done') and (args.get('owner_requested') is not True or not args.get('rationale','').strip()):
                raise DomainError('forbidden', {'blocked':'Blocked','needs_input':'Needs input','done':'Done'}[task['status']] + ' removal requires an owner instruction and rationale (owner_requested: true)')
        return ctx, agent, state

    def task_update_hint(self, ctx, args, operation):
        """Advisory only: never mutate the board or require Attention session ownership."""
        if ctx.principal_kind != 'agent':
            return None
        status = (args.get('status', 'done') if operation == 'tasks_complete'
                  else args.get('changes', {}).get('status'))
        if status == 'waiting':
            return 'Waiting is for an external party. Otherwise, check state and Workers.'
        if status == 'needs_input':
            return 'Create an owner_only Signoff with source pointing to the Task, or link the existing approval with signoffs_source_link. Needs input is derived; reassess the work after the response.'
        if status != 'working':
            return None
        with self.runtime.database.read() as uow:
            agent = ctx.principal_id
            if not enrolled_board(uow, agent):
                return None
            key = 'attention-board-transition'
        return self.runtime.resolver.require_agentic_view().runtime_instructions().render(key) if key else None

    def mutation_hint(self, ctx, args, operation):
        """Optional MCP guidance after commit; never part of a write or durable receipt."""
        if ctx.principal_kind != 'agent':
            return None
        next_actor = False
        if operation in ('attention_add', 'todo_add'):
            with self.runtime.database.read() as uow:
                current, agent = self.context(ctx, args, uow)
                task = self.board_task(current, agent, args['task'], uow, notes=False)
                next_actor = not task.get('worker_ids')
        else:
            return None
        instructions = self.runtime.resolver.require_agentic_view().runtime_instructions()
        hint = instructions.render('attention-board-transition')
        return hint + instructions.render('attention-next-actor') if next_actor else hint

    def add_result(self, ctx, agent, ref, task, uow):
        # Confirm this membership without loading unrelated Tasks inside the write.
        membership = self.task_membership(uow, agent, ref)
        result = {'agent_id': agent, 'membership_id': membership['id'],
                  'membership_revision': membership['revision'], 'task': ref,
                  'revision': self.state(uow, agent)['revision']}
        return result

    def apply(self, ctx, plan, uow):
        args, op = plain(plan.arguments), plan.operation_name
        ctx, agent, state = self.validate(op, ctx, args, uow)
        op = op.replace('todo_', 'attention_', 1)
        now = timestamp(self.clock)
        if op == 'attention_add':
            task = self.board_task(ctx,agent,args['task'],uow,notes=False)
            if self.task_membership(uow,agent,args['task']): return self.add_result(ctx,agent,args['task'],task,uow)
            if agent not in task.get('worker_ids', ()):
                # Adding a Task to a board is taking the work: the board's agent becomes a recorded worker, and the
                # entry follows from that write. The Task's own event tells the agent when someone else did it.
                self.write_task(ctx, uow, args['task'], task['revision'], {'worker_ids': [*task.get('worker_ids', ()), agent]})
            if not self.task_membership(uow,agent,args['task']):
                # Already a recorded worker, with no entry yet.
                self.enter(uow,agent,args['task'],task['created_at'],ctx.principal_id,now)
                emit_event(uow,project_id=args['task']['project_id'],source_type='tasks',source_id=args['task']['id'],source_revision=task['revision'],actor_id=ctx.principal_id,event_type='attention_added',summary='Added to Attention board',required={agent})
        elif op == 'attention_remove':
            row = uow.connection.execute('SELECT * FROM attention_memberships WHERE id=?',(args['membership_id'],)).fetchone()
            ref = {'type':'task','id':row['task_id'],'project_id':row['task_project_id']}
            task = self.board_task(ctx,agent,ref,uow,lifecycle_only=True)
            self.membership_event(uow,agent,row['id'],ref,row['task_created_at'],ctx.principal_id,'removed',now,owner_requested=args.get('owner_requested',False),rationale=args.get('rationale',''))
            uow.connection.execute('DELETE FROM attention_memberships WHERE id=?',(row['id'],))
            uow.connection.execute('UPDATE agent_attention SET revision=revision+1,updated_at=? WHERE agent_id=?',(now,agent))
            emit_event(uow,project_id=ref['project_id'],source_type='tasks',source_id=ref['id'],source_revision=task['revision'],actor_id=ctx.principal_id,event_type='attention_removed',summary='Removed from Attention board',required={agent})
            if agent in task_workers(task) and on_boards(task):
                # Leaving the board is giving the work up: the agent stops being a recorded worker of the Task.
                self.write_task(ctx, uow, ref, task['revision'], {'worker_ids': sorted(task_workers(task) - {agent})})
        if op == 'attention_add':
            return self.add_result(ctx,agent,args['task'],task,uow)
        if op == 'attention_remove':
            return {'agent_id': agent, 'membership_id': args['membership_id'],
                    'removed': True, 'revision': self.state(uow, agent)['revision']}
        raise ValueError('Unknown Todo mutation')


def register_attention(runtime):
    existing = getattr(runtime.application, 'ordubashy_attention', None)
    return existing if existing is not None else Attention(runtime).register()
