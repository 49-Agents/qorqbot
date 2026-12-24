"""Shared Todo boards for the configured Ordubashy and permanent workers.

A board is not a second record of who does what. The Task says that: its recorded workers. A board entry exists for
each recorded worker that keeps a board, for as long as the Task is open and not archived, and it is written by
``follow_task`` in the same transaction as the Task write that changed the workers or the state. Adding a Task to a
board records the board's agent as a worker of the Task; removing it takes the agent off the Task. Focus is a pointer
to one of the board's Tasks, and focusing on an open, waiting or blocked Task marks it working.
"""


from qorqut_agentic.behavior.tool_help import text as instruction_text
from dataclasses import replace
from datetime import datetime, timedelta
import json

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, page, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, InvocationOptions, Principal, new_id, plain
from qorqut_operations.discussion import emit_event
from qorqut_operations.records.references import KINDS, Ref, References
from qorqut_operations.signoffs.lookup import reference_kind
from qorqut_operations.tasks.events import STEP_EVENTS
from qorqut_operations.tasks.workers import People, project_workers
from qorqut.management.identity import configured_ordubashy, is_active_installation_owner

ID = {'type': 'string', 'minLength': 1, 'maxLength': 200}
REF = schema({'type': ID, 'id': ID, 'project_id': {'type': ['string', 'null']}}, ('type', 'id'))
TASK = schema({'type': {'const': 'task'}, 'id': ID, 'project_id': {'type': ['string', 'null']}}, ('type', 'id'))
REV = {'type': 'integer', 'minimum': 0}
OPEN_WORK_LIMIT = 50
# Delegated work the coordinator's reminder calls quiet, and how many such Tasks it lists.
STALLED_AFTER = timedelta(minutes=10)
STALLED_LIMIT = 10
# How many delegated Tasks' plans one reminder reads from the workflow store, longest untouched first.
PLAN_READ_LIMIT = 30
OPEN_WORK = ("SELECT t.project_id,t.id,t.title,t.status,t.created_at,t.updated_at,t.due,t.snoozed_until,t.worker_ids_json,"
             "t.fields_json "
             "FROM tasks t WHERE t.archived=0 AND t.status NOT IN ('done','cancelled') "
             "AND coalesce(json_extract(t.fields_json,'$.\"$task\".task_type'),'task')='task' "
             "AND NOT EXISTS (SELECT 1 FROM projects b WHERE b.id=t.project_id AND b.archived_at IS NOT NULL) "
             "AND NOT EXISTS (SELECT 1 FROM crm_entries e WHERE e.record_task_id=t.id AND e.record_project_id IS t.project_id "
             "AND e.removed=0) ORDER BY t.updated_at, t.id")
CLOCK_FIELDS = frozenset({'board_mode', 'board_due_at', 'focus_due_at', 'last_agent_activity_at', 'last_owner_message_at', 'reminder_sequence'})
# ``project_archived``: a Task in an archived project is retained but is not current work, so it is left out like
# any other Task the agent can no longer read instead of failing the whole read.
UNREADABLE = frozenset({'forbidden', 'policy_denied', 'invalid_policy', 'not_found', 'operation_unavailable',
                        'project_archived'})


def board_agent(uow, agent_id):
    """An agent that keeps a Todo board: the configured Ordubashy or an active permanent worker."""
    if not agent_id:
        return False
    if agent_id == configured_ordubashy(uow):
        return True
    from qorqut.agents.worker_access import is_worker
    return is_worker(uow.connection, agent_id)


def enrolled_board(uow, agent_id):
    """A board that adopted Todo: Ordubashy, or a worker whose first explicit membership created its state row.

    The existing ``agent_attention`` row is the enrollment marker, so an empty-board read and an agent that never chose a
    Todo item keep their previous current-work behaviour and gain no reminder state.
    """
    if not board_agent(uow, agent_id):
        return False
    if agent_id == configured_ordubashy(uow):
        return True
    return uow.connection.execute('SELECT 1 FROM agent_attention WHERE agent_id=?', (agent_id,)).fetchone() is not None


def enrolled_boards(uow):
    """Every board that currently owns reminder state, in a stable order."""
    from qorqut.agents.worker_access import is_worker
    coordinator = configured_ordubashy(uow)
    found = [coordinator] if coordinator else []
    for row in uow.connection.execute('SELECT agent_id FROM agent_attention ORDER BY agent_id'):
        if row[0] != coordinator and is_worker(uow.connection, row[0]):
            found.append(row[0])
    return found


def acts_on(task, agent_id, coordinator):
    """Whether a board Task is this agent's to move.

    Ordubashy answers for everything on his board. A worker moves a Task only while it is one of its Workers (who must
    act next); a Task that names someone else is waiting on them and one that names nobody is not assigned work,
    however long either stays listed, so it neither drives that worker's reminders nor is offered to it as a candidate."""
    if agent_id == coordinator:
        return True
    workers = task.get('worker_ids_json') or []
    if isinstance(workers, str):
        workers = json.loads(workers)
    return agent_id in workers


def task_workers(row):
    """The recorded workers of a stored Task row, whichever way the row was read."""
    value = row.get('worker_ids_json') or []
    return set(json.loads(value) if isinstance(value, str) else value)


def queue_rank(row):
    """Where a Task stands in its worker's queue: the rank its hand-over gave it, or zero for a Task that has none."""
    fields = row.get('fields_json') or {}
    if isinstance(fields, str):
        fields = json.loads(fields)
    typed = fields.get('$task') if isinstance(fields, dict) else None
    value = typed.get('queue_rank') if isinstance(typed, dict) else None
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def on_boards(row):
    """A Task that belongs on its workers' boards: open and not archived."""
    return row['status'] not in ('done', 'cancelled') and not row.get('archived')


# An open Task in one of these states is not being worked: it waits on someone or something else.
PAUSED = frozenset({'waiting', 'blocked', 'needs_input'})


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
            'projection': {'enum': ['detail', 'summary', 'focus'],
                'description': instruction_text('attention-detail-includes-full-tasks-summary-returns-board-rows')},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'cursor': {'type': 'string', 'maxLength': 2000}}),
            **common, effect_kind='read', read=lambda c,a,o,u: self.read(c,a,u)))
        ops = {
            'attention_add': ({'task': TASK, 'expected_revision': REV}, ('task',)),
            'attention_remove': ({'membership_id': ID, 'expected_membership_revision': REV,
                'owner_requested': {'type': 'boolean'}, 'rationale': {'type': 'string', 'maxLength': 4000}}, ('membership_id', 'expected_membership_revision')),
            # Focus is a pointer to the Task; what is being done is the Task's own next_step. ``intent`` is still accepted.
            'attention_focus_set': ({'focus': REF, 'task': TASK, 'intent': {'type': 'string', 'maxLength': 1000},
                'expected_revision': REV}, ('focus', 'task')),
            'attention_focus_clear': ({'expected_revision': REV}, ()),
            'attention_workflow_update': ({'run_id': ID, 'expected_revision': REV,
                'state': {'enum': ['blocked', 'ready', 'detached']}, 'blocker_key': ID,
                'reason': {'type': 'string', 'maxLength': 2000}, 'resume_context': {'type': 'string', 'maxLength': 4000},
                'related_refs': {'type': 'array', 'maxItems': 100, 'items': REF}}, ('run_id', 'expected_revision', 'state')),
        }
        # A reference names its record by type and id; the record's project is found from the id.
        references = {'attention_add': (Ref(('task',), kind='task'),),
                      'attention_focus_set': (Ref(('focus',)), Ref(('task',), kind='task')),
                      'attention_workflow_update': (Ref(('related_refs', '*')),)}
        kinds = {**KINDS, 'signoff': reference_kind(self.app.signoffs)}
        descriptions = {
            'attention_focus_set': 'Point your todo_focus at the Task you are working on: pass the same Task reference as focus and task. An open, waiting or blocked Task is marked working in the same write; a Task that needs input cannot take a focus until its request is answered. expected_revision is optional: when given, the call is refused only if your own todo_focus changed since that revision.',
            'attention_focus_clear': 'Clear your todo_focus. expected_revision is optional: when given, the call is refused only if your own todo_focus changed since that revision.',
        }
        for name, (fields, required) in ops.items():
            self.app.registry.register(OperationDescriptor(name, schema({**shared, **fields}, required), **common,
                description=descriptions.get(name, ''),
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
            if ctx.delegation_assignment_id is not None:
                raise DomainError('forbidden', 'Delegated identities cannot change Attention')
            owner = self.inbox.session_owner(ctx, ctx.inbox_session_id, uow)
            if not ctx.session_registration_id or json.loads(owner['binding_json']).get('registration_id') != ctx.session_registration_id:
                raise DomainError('inbox_generation_stale', 'Native registration does not match the current binding')
        return ctx, agent

    def board_target(self, ctx, args, uow):
        """Resolve the selected board from the actor's own identity and the existing worker-management authority."""
        from qorqut.agents.worker_access import require_worker_manager
        coordinator = configured_ordubashy(uow)
        requested = args.get('agent_id')
        if ctx.principal_kind == 'agent':
            actor = ctx.principal_id
            if requested is None or requested == actor:
                target = actor
            elif actor != coordinator:
                raise DomainError('forbidden', 'A worker reads and maintains only its own Todo board')
            else:
                require_worker_manager(ctx, uow, requested)
                target = requested
        else:
            if not is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind):
                raise DomainError('forbidden', 'Attention requires the installation owner or Ordubashy')
            if requested is None or requested == coordinator:
                if not coordinator:
                    raise DomainError('not_found', 'Configured Ordubashy is unavailable')
                target = coordinator
            else:
                require_worker_manager(ctx, uow, requested)
                target = requested
        if not board_agent(uow, target):
            raise DomainError('not_found', 'Todo is available for the configured Ordubashy and active permanent workers')
        return target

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
        row = uow.connection.execute('SELECT * FROM agent_attention WHERE agent_id=?', (agent_id,)).fetchone()
        data = dict(row) if row else {'agent_id': agent_id, 'revision': 0, 'focus_json': None, 'work_task_json': None,
            'intent': '', 'focus_generation': 0, 'focus_started_at': None, 'last_agent_activity_at': None,
            'last_owner_message_at': None, 'board_mode': 'empty', 'board_due_at': None, 'focus_due_at': None,
            'reminder_sequence': 0, 'updated_at': None, 'focus_revision': 0, 'board_reminded_key': None}
        for key in ('focus_json', 'work_task_json'):
            if isinstance(data[key], str): data[key] = json.loads(data[key])
        return data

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

        Runs inside the approved archive's own write. Each entry leaves the history record an ordinary removal does,
        a workflow working on the Task is detached and a focus on it is cleared. No inbox event is sent, because an
        archived project is not current work. The Tasks are retained; restoring the project does not re-add them."""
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
        if on_boards(row) and row['status'] in PAUSED:
            self.release_focus(uow, ref)
        present = {entry['agent_id'] for entry in entries if entry['task_created_at'] == row['created_at']}
        added = 0
        for agent in sorted(held - had - present):
            if board_agent(uow, agent):
                self.enter(uow, agent, ref, row['created_at'], actor_id, timestamp(self.clock))
                added += 1
        return {'added': added, 'removed': removed}

    def release_focus(self, uow, ref):
        """A Task written as waiting, blocked or needing input is not being worked, so a focus on it is cleared and the
        dashboard stops showing the agent as on it. Only a plain Task focus is cleared: a workflow focus keeps its own
        pause and detach rules."""
        agents = [row[0] for row in uow.connection.execute(
            "SELECT agent_id FROM agent_attention WHERE json_extract(work_task_json,'$.id')=? "
            "AND json_extract(work_task_json,'$.project_id') IS ? ORDER BY agent_id", (ref['id'], ref['project_id']))]
        for agent in agents:
            state = self.state(uow, agent)
            if state['focus_json'] == state['work_task_json'] == ref:
                self.clear_focus(uow, agent, 'task_paused')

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

    def start_work(self, ctx, uow, ref):
        """Focusing on an open, waiting or blocked Task marks it working in the same write."""
        task = self.task(ctx, ref, uow, lifecycle_only=True)
        if task['status'] in ('open', 'waiting', 'blocked'):
            self.write_task(ctx, uow, ref, task['revision'], {'status': 'working'})

    def release(self, uow, rows, actor_id, rationale):
        """Remove board entries as an ordinary removal does: history record, workflow detached, focus on the Task cleared."""
        now = timestamp(self.clock)
        for row in rows:
            agent = row['agent_id']
            ref = {'type': 'task', 'id': row['task_id'], 'project_id': row['task_project_id']}
            self.membership_event(uow, agent, row['id'], ref, row['task_created_at'], actor_id, 'removed', now,
                                  rationale=rationale)
            uow.connection.execute('DELETE FROM attention_memberships WHERE id=?', (row['id'],))
            uow.connection.execute("UPDATE attention_workflows SET detached_at=?,updated_at=?,revision=revision+1 "
                "WHERE agent_id=? AND detached_at IS NULL AND json_extract(work_task_json,'$.id')=? "
                "AND json_extract(work_task_json,'$.project_id') IS ?", (now, now, agent, ref['id'], ref['project_id']))
            if self.state(uow, agent)['work_task_json'] == ref:
                self.clear_focus(uow, agent, 'membership_removed')
            uow.connection.execute('UPDATE agent_attention SET revision=revision+1,updated_at=? WHERE agent_id=?', (now, agent))
        return len(rows)

    def workers_named(self, ctx, ref, task, worker_ids, uow):
        """Naming a permanent worker as a Task's Worker is the assignment, so the same write lists the Task on that
        worker's Todo; returns the boards it filled.

        The caller must be someone ``todo_add`` already lets fill that board: the installation owner or Ordubashy for any
        worker, or the worker for its own, and its policy must allow the board write. Ordubashy's own board, a closed or
        archived Task, a delegated identity and a worker that cannot read the Task are left alone, and nothing is ever
        removed here. No event of its own is sent: the Task write's event follows, and board membership makes the
        worker one of its required recipients."""
        if task.get('archived') or task.get('status') in ('done', 'cancelled') or ctx.delegation_assignment_id is not None:
            return []
        from qorqut.agents.worker_access import is_worker
        coordinator = configured_ordubashy(uow)
        manager = (is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind)
                   or (ctx.principal_kind == 'agent' and ctx.principal_id == coordinator))
        targets = [agent for agent in worker_ids if agent != coordinator and is_worker(uow.connection, agent)
                   and (manager or (ctx.principal_kind == 'agent' and ctx.principal_id == agent))
                   and not self.task_membership(uow, agent, ref)]
        if not targets:
            return []
        try:
            actor = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
            self.app.authorize(actor, self.app.registry.get('attention_add'), (), uow, namespace='global')
        except DomainError as error:
            if error.code not in UNREADABLE: raise
            return []
        now, filled = timestamp(self.clock), []
        for agent in targets:
            try:
                self.task(self.app.policy.context_for(agent, project_id=None, review_project_id=None, uow=uow),
                          ref, uow, lifecycle_only=True)
            except DomainError as error:
                if error.code not in UNREADABLE: raise
                continue
            self.ensure(uow, agent)
            membership_id = new_id()
            uow.connection.execute('INSERT INTO attention_memberships(id,agent_id,task_project_id,task_id,task_created_at,created_at) VALUES(?,?,?,?,?,?)',
                (membership_id, agent, ref['project_id'], ref['id'], task['created_at'], now))
            self.membership_event(uow, agent, membership_id, ref, task['created_at'], ctx.principal_id, 'added', now,
                                  rationale='Named as Worker')
            uow.connection.execute('UPDATE agent_attention SET revision=revision+1,updated_at=? WHERE agent_id=?', (now, agent))
            filled.append(agent)
        return filled

    def task_membership(self, uow, agent_id, task_ref):
        row = uow.connection.execute('SELECT * FROM attention_memberships WHERE agent_id=? AND task_project_id IS ? AND task_id=?',
            (agent_id, task_ref['project_id'], task_ref['id'])).fetchone()
        return dict(row) if row else None

    def authorized_task(self, uow, ctx, agent_id, task_ref):
        ctx, current = self.context(ctx, {}, uow)
        if current != agent_id: raise DomainError('forbidden', 'Attention board changed')
        task = self.board_task(ctx, agent_id, task_ref, uow)
        membership = self.task_membership(uow, agent_id, task_ref)
        if not membership or membership['task_created_at'] != task['created_at']:
            raise DomainError('not_found', 'Work item is not on Todo')
        if task.get('archived'):
            raise DomainError('validation_error', 'Todo requires an unarchived work item')
        return {'task': task, 'membership': membership}

    def set_focus(self, uow, ctx, agent_id, *, focus, task, intent, expected_focus_generation):
        state = self.state(uow, agent_id)
        if state['focus_generation'] != expected_focus_generation: return False
        args = {'focus':focus, 'task':task, 'intent':intent, 'expected_revision':state['revision']}
        ctx, current, state = self.validate('attention_focus_set', ctx, args, uow)
        if current != agent_id: raise DomainError('forbidden', 'Attention board changed')
        self._set_focus(uow, agent_id, state, args, timestamp(self.clock))
        self.start_work(ctx, uow, task)
        return True

    def _set_focus(self, uow, agent, state, args, now):
        changed = state['focus_json'] != args['focus'] or state['work_task_json'] != args['task']
        intent = (args.get('intent') or '').strip()
        if changed or state['intent'] != intent:
            self.ensure(uow,agent)
            if changed: self.cancel_reminders(uow,agent,now)
            uow.connection.execute('UPDATE agent_attention SET focus_json=?,work_task_json=?,intent=?,focus_generation=focus_generation+?,focus_started_at=?,focus_due_at=?,board_due_at=NULL,updated_at=?,focus_revision=CASE WHEN ? THEN revision+1 ELSE focus_revision END,revision=revision+1 WHERE agent_id=?',
                (json.dumps(args['focus']),json.dumps(args['task']),intent,int(changed),now if changed else state['focus_started_at'],None if changed else state['focus_due_at'],now,int(changed),agent))

    def clear_focus(self, uow, agent_id, reason):
        state = self.state(uow, agent_id)
        if not state['focus_json']: return
        now = timestamp(self.clock)
        uow.connection.execute("UPDATE agent_attention SET focus_json=NULL,work_task_json=NULL,intent='',focus_generation=focus_generation+1,focus_started_at=NULL,focus_due_at=NULL,board_due_at=NULL,board_mode='empty',updated_at=?,focus_revision=revision+1,revision=revision+1 WHERE agent_id=?", (now, agent_id))
        self.cancel_reminders(uow, agent_id, now, focus_only=True)

    def cancel_reminders(self, uow, agent, now, *, focus_only=False):
        uow.connection.execute("UPDATE attention_reminders SET state=CASE WHEN emission_started_at IS NOT NULL THEN 'uncertain' ELSE 'cancelled' END,updated_at=?,revision=revision+1 WHERE agent_id=? AND state IN ('pending','claimed')" + (" AND kind IN ('focus','workflow_detach')" if focus_only else ''), (now, agent))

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

    def resolve(self, ctx, agent, ref, uow):
        if ref['type'] == 'workflow':
            row = uow.connection.execute('SELECT * FROM attention_workflows WHERE agent_id=? AND run_id=?', (agent, ref['id'])).fetchone()
            if ref['project_id'] is not None or not row or row['detached_at'] or row['paused']:
                raise DomainError('not_found', 'Workflow association is unavailable')
            self.task(ctx, json.loads(row['work_task_json']), uow, lifecycle_only=True)
            return {**ref, 'label': row['workflow_name']}
        return self.runtime.focus.resolve(ctx, ref, uow)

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
            if kind in ('board_normal', 'board_reassess'):
                return not state['focus_json'] and self.board_mode(uow, agent_id) == kind.removeprefix('board_')
            if kind not in ('focus','workflow_detach') or not state['focus_json'] or state['focus_generation'] != focus_generation: return False
            if agent_id != configured_ordubashy(uow) and state['focus_json'] != state['work_task_json']: return False
            work = self.authorized_task(uow, ctx, agent_id, state['work_task_json'])['task']
            # A snoozed Task was deferred on purpose: its focus reminder waits for the snooze to end instead of
            # waking the agent every few minutes to say it is still waiting.
            if kind == 'focus' and (work.get('snoozed_until') or '') > timestamp(self.clock): return False
            focus = state['focus_json']
            self.resolve(self.board_context(ctx, agent_id, uow), agent_id, focus, uow)
            if focus['type'] == 'workflow':
                workflow = uow.connection.execute('SELECT consumer_id,paused,detached_at,blocked_since,blocker_key FROM attention_workflows WHERE agent_id=? AND run_id=?', (agent_id,focus['id'])).fetchone()
                if not workflow or workflow['consumer_id'] != consumer_id or workflow['paused'] or workflow['detached_at']: return False
                if kind == 'workflow_detach': return bool(workflow['blocked_since'] and workflow['blocker_key'])
            return kind == 'focus'
        except DomainError:
            return False

    def related_reminder(self, uow, agent_id, event):
        """A genuine reminder occurrence while Focused: the current occurrence addressed to this agent passes when it is
        explicitly time-critical or when its linked item is related to the work by the same structured matching as any other
        event. Nothing is inferred from its text or due time, and nothing here changes focus, work or any task."""
        from qorqut.reminders.delivery import current_payload
        payload = current_payload(self.app, uow, event)
        if payload is None or payload.get('recipient_id') != agent_id: return False
        if not self.state(uow, agent_id)['focus_json'] or payload.get('time_critical') is True: return True
        link = payload.get('linked_item')
        if not isinstance(link, dict) or not link.get('type') or not link.get('id'): return False
        return self.related_event(uow, agent_id, {'source_type': link['type'], 'source_id': link['id'], 'project_id': link.get('project_id')})

    def related_event(self, uow, agent_id, event):
        event = dict(event)
        if event.get('source_type') == 'reminders': return self.related_reminder(uow, agent_id, event)
        state = self.state(uow, agent_id)
        if not state['focus_json']: return True
        installation = uow.repository('installation').get('service')
        owner = (installation or {}).get('owner_principal_id')
        if event.get('actor_id') == owner and event.get('source_type') == 'owner_conversations': return True
        # Every Signoff event and every operational-item thread message (the canonical note_added marker, possibly coalesced
        # with field changes) passes whoever wrote it and whatever it concerns. The caller has already applied source
        # authorization; field-only changes to other items still wait. Nothing here changes focus or any task.
        if (event.get('source_type') == 'signoffs'
                or 'note_added' in (event.get('event_type') or '').split(',')): return True
        # A plan step event is addressed to exactly the agent that must know: the coordinator of a step that waits for
        # his confirmation or that he tagged to hear of, the worker of the decision on a step it handed in. The worker
        # has gone on to another Task by then and the coordinator keeps a Focus of his own, so it passes like a note.
        if event.get('source_type') == 'tasks' and set((event.get('event_type') or '').split(',')) & set(STEP_EVENTS): return True
        if event.get('source_type') == 'agent_messages':
            message = uow.connection.execute('SELECT current_sender_id,current_recipient_id FROM agent_messages WHERE id=?', (event.get('source_id'),)).fetchone()
            if message and message['current_recipient_id'] == agent_id and message['current_sender_id'] in (
                    owner, configured_ordubashy(uow)): return True
        refs = [state['focus_json'], state['work_task_json']]
        focus = state['focus_json']
        if focus['type'] == 'workflow':
            row = uow.connection.execute('SELECT related_refs_json FROM attention_workflows WHERE agent_id=? AND run_id=?', (agent_id,focus['id'])).fetchone()
            if row: refs.extend(json.loads(row[0]))
        if event.get('source_type') == 'operational_assignments':
            row = uow.connection.execute('SELECT project_id,scope_json,links_json FROM operational_assignments WHERE id=? AND parent_principal_id=?', (event.get('source_id'),agent_id)).fetchone()
            if row:
                links = json.loads(row['links_json'])
                scope = json.loads(row['scope_json'])
                def matches(ref):
                    return (ref and ref['type'] == 'task' and ref['id'] in links.get('tasks', []) and
                        (ref['project_id'] == row['project_id'] or
                         (row['project_id'] is None and ref['project_id'] in scope.get('allowed_project_ids', []))))
                if any(matches(ref) for ref in refs): return True
        if event.get('source_type') == 'agent_messages':
            message = uow.connection.execute('SELECT delegation_assignment_id FROM agent_messages WHERE id=?', (event.get('source_id'),)).fetchone()
            if message and message['delegation_assignment_id']:
                return self.related_event(uow, agent_id, {'source_type':'operational_assignments','source_id':message['delegation_assignment_id']})
        source_map = {'tasks':'task', 'actions':'action', 'signoffs':'signoff', 'documents':'material', 'data_tables':'table'}
        kind = source_map.get(event.get('source_type'), event.get('source_type'))
        work = state['work_task_json']
        if kind == 'task' and work and work['project_id'] == event.get('project_id'):
            if uow.connection.execute("SELECT 1 FROM relationships WHERE project_id IS ? AND from_type='task' AND from_id=? AND role='blocked_by' AND to_type='task' AND to_id=?", (work['project_id'],work['id'],event.get('source_id'))).fetchone(): return True
        return any(ref and ref['type'] == kind and ref['id'] == event.get('source_id') and ref['project_id'] == event.get('project_id') for ref in refs)

    def workflow_summary(self, uow, agent, run_id):
        """Narrow read-only projection of the exact focused run; never raw arguments, outputs or events."""
        row = uow.connection.execute('SELECT workflow_name,blocked_since,blocker_reason,paused,detached_at FROM attention_workflows WHERE agent_id=? AND run_id=?', (agent, run_id)).fetchone()
        unavailable = {'unavailable': True, 'run_id': run_id}
        layer = getattr(self.runtime, 'agentic_layer', None)
        if row is None or layer is None: return unavailable
        try:
            run = layer.workflows.get(run_id)['run']
            if run.get('run_id') != run_id or run.get('actor') != {'actor_id': agent, 'actor_kind': 'agent'}: return unavailable
            steps = [{'id': str(step['id'])[:200], 'label': str(step['id'])[:200], 'status': str(step.get('state'))[:40]} for step in run['steps']]
            current = next((step for step in steps if step['status'] == 'active'), None) or next((step for step in steps if step['status'] != 'completed'), None)
            if current and run['state'] in ('running', 'paused', 'waiting_arguments'): current['current'] = True
            blocked = bool(row['blocked_since']) and run['state'] not in ('completed', 'cancelled')
            return {'run_id': run_id, 'name': row['workflow_name'], 'state': str(run['state'])[:40], 'paused': bool(row['paused']),
                'detached': bool(row['detached_at']), 'steps': steps, 'blocked': blocked,
                'blocker_reason': (row['blocker_reason'] or '')[:1000] if blocked else ''}
        except Exception: return unavailable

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
        memberships = (() if projection == 'focus' else uow.connection.execute(
            'SELECT * FROM attention_memberships WHERE agent_id=?', (agent,)))
        for row in memberships:
            ref = {'type':'task','id':row['task_id'],'project_id':row['task_project_id']}
            try:
                # Ordering and membership checks need lifecycle fields, not
                # every Task's notes, related records and worker projections.
                task = self.board_task(ctx, agent, ref, uow, lifecycle_only=True)
                if task.get('created_at') != row['task_created_at']: continue
            except DomainError as error:
                if error.code not in UNREADABLE: raise
                continue
            items.append({'membership_id':row['id'], 'membership_revision':row['revision'], 'task_ref':ref, 'task':task, 'added_at':row['created_at'],
                          'queue_rank':queue_rank(task)})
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
            # Within one state the queue order set at hand-over comes first; a Task without one keeps its place by date.
            return (rank, inverted, item['queue_rank'], item['added_at'], item['membership_id'])
        selected, next_cursor = page(items, args, None, 'attention_get:'+agent, key=ordering, reverse=False)
        # Existing callers retain full Tasks. The board opts into compact rows,
        # and the workflow header opts into focus only instead of reading a board.
        people = People(uow) if projection == 'summary' and selected else None
        for item in selected:
            item['task'] = (self.task_summary(item['task'], uow, people) if projection == 'summary'
                            else self.board_task(ctx, agent, item['task_ref'], uow, notes=notes))
        focus = state['focus_json']
        intent, task_ref, next_step = state['intent'], state['work_task_json'], ''
        if focus:
            try:
                # What the agent is doing is the focused Task's own next step; the board keeps no second sentence.
                focused = self.board_task(ctx, agent, task_ref, uow, lifecycle_only=True)
                fields = focused.get('fields_json') or {}
                fields = json.loads(fields) if isinstance(fields, str) else fields
                next_step = (fields.get('$task') or {}).get('next_step', '')
                if ctx.principal_kind != 'agent' or ctx.principal_id != agent:
                    self.resolve(self.board_context(ctx, agent, uow), agent, focus, uow)
                focus = self.resolve(ctx, agent, focus, uow)
            except DomainError as error:
                if error.code not in UNREADABLE: raise
                focus, task_ref, intent, next_step = {'unavailable': True}, None, '', ''
        installation = uow.repository('installation').get('service')
        workflow = None
        if state['focus_json'] and state['focus_json'].get('type') == 'workflow' and not focus.get('unavailable'):
            workflow = self.workflow_summary(uow, agent, state['focus_json']['id'])
        return {'agent_id':agent, 'owner_id':installation['owner_principal_id'], 'revision':state['revision'],
            'attention':{'state':'focused' if state['focus_json'] else 'unfocused','focus':focus,'task':task_ref,'intent':intent,
                'next_step':next_step,
                'focus_generation':state['focus_generation'],'focus_started_at':state['focus_started_at'],'updated_at':state['updated_at'],
                **({'workflow': workflow} if workflow else {})},
            'items':selected, 'next_cursor':next_cursor,
            **(self.open_work(uow, agent) if projection != 'focus' and not args.get('cursor') and agent == configured_ordubashy(uow) else {})}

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

    def team(self, uow, coordinator, now, plans=None):
        """What the coordinator oversees, for his reminder: who is free and which delegated work has gone quiet.

        ``available``: active workers that no open or working Task names. ``stalled``: open or working Tasks held by an
        active worker (not only by a person) and not by the coordinator, not snoozed, with no update for STALLED_AFTER, oldest first.
        ``blocked``: blocked Tasks held the same way, whenever they were last updated, so one that stays blocked keeps
        being shown. Read from the
        Tasks like ``open_work``; nothing here is written.

        ``plans`` reads where a Task's plan stands (``TaskPlans.standing``), or answers ``None`` when it cannot. With it,
        ``awaiting`` lists every Task that is not closed or archived whose step in hand waits for the coordinator's
        confirmation, with the step and the note it was handed in with: also a Task that is snoozed, parked in another
        state or held by the coordinator too, because the step waits for him all the same. Such a Task is not stalled,
        however long ago it was updated: its worker is rightly on other work. A stalled or blocked Task that has a plan
        says where the plan stands. At most PLAN_READ_LIMIT plans are read, longest untouched first; ``plans_unread``
        counts the Tasks whose plan was not read, which are listed by the Task alone."""
        from qorqut.agents.task_plans import position
        from qorqut.agents.global_scope import active_role_holders
        from qorqut.agents.roles import GLOBAL_WORKER_ROLE
        names = {row[0]: row[1] for row in uow.connection.execute('SELECT id, display_name FROM principals')}
        workers = active_role_holders(uow.connection, GLOBAL_WORKER_ROLE)
        cutoff = timestamp(lambda: datetime.fromisoformat(now.replace('Z', '+00:00')) - STALLED_AFTER)
        busy, stalled, blocked, awaiting, reads, unread = set(), [], [], [], 0, 0
        for row in uow.connection.execute(OPEN_WORK):
            held = json.loads(row['worker_ids_json'] or '[]')
            live = row['status'] in ('open', 'working', 'blocked')
            if live and row['status'] != 'blocked':
                busy.update(held)
            # What the stalled and blocked lists show; a step that waits for confirmation is listed beyond it.
            overseen = (live and bool(set(held) & set(workers)) and coordinator not in held
                        and not (row['snoozed_until'] or '') > now)
            entry = {'id': row['id'], 'project_id': row['project_id'], 'title': row['title'], 'status': row['status'],
                     'workers': [names.get(worker) or '' for worker in held], 'updated_at': row['updated_at']}
            fields = json.loads(row['fields_json'] or '{}') if plans is not None else {}
            found = None
            if isinstance(fields.get('$task'), dict) and fields['$task'].get('plan'):
                if reads < PLAN_READ_LIMIT:
                    reads += 1
                    found = plans({'id': row['id'], 'project_id': row['project_id'], 'created_at': row['created_at'],
                                   'fields_json': fields})
                else:
                    unread += 1
            if found:
                entry['plan'] = position(found)
            if found and found.get('awaiting_review'):
                awaiting.append({**{key: entry[key] for key in ('id', 'project_id', 'title', 'workers')},
                                 'step': found['id'], 'position': entry['plan'], 'text': found['text'],
                                 **({'note': found['note']} if found.get('note') else {})})
            if not overseen:
                continue
            if row['status'] == 'blocked':
                blocked.append(entry)
            elif row['updated_at'] <= cutoff and not (found and found.get('awaiting_review')):
                stalled.append(entry)
        return {'available': [names.get(agent) or agent for agent in workers if agent not in busy],
                'stalled': stalled[:STALLED_LIMIT], 'stalled_count': len(stalled),
                'blocked': blocked[:STALLED_LIMIT], 'blocked_count': len(blocked),
                'awaiting': awaiting[:STALLED_LIMIT], 'awaiting_count': len(awaiting), 'plans_unread': unread}

    def prepare(self, op, ctx, args, uow):
        self.validate(op, ctx, args, uow)
        return PlanBuilder(ctx, op, args, 'Update Todo', namespace='global', affected_scope={'kind':'global'}).build()

    def validate(self, op, ctx, args, uow):
        ctx, agent = self.context(ctx, args, uow)
        if op.startswith('todo_'):
            self.alias_authorize(ctx, op, uow)
            op = op.replace('todo_', 'attention_', 1)
        state = self.state(uow, agent)
        if 'expected_revision' in args:
            if op in ('attention_focus_set', 'attention_focus_clear'):
                if args['expected_revision'] < state['focus_revision']:
                    raise DomainError('revision_conflict', 'Your todo_focus changed since you last read your Todo; reread it',
                                      current_revision=state['revision'])
            elif args['expected_revision'] != state['revision']:
                raise DomainError('revision_conflict', 'Todo changed; reread it', current_revision=state['revision'])
        if op in ('attention_focus_set', 'attention_workflow_update') and not (
                ctx.principal_kind == 'agent' and ctx.principal_id == agent):
            # A manager reads and curates membership; the native focus stays the board agent's own declaration. A manager
            # may still clear it (attention_focus_clear): a worker that stopped must not keep a stale focus nobody can lift.
            raise DomainError('forbidden', "A board's todo_focus is set by its own agent")
        if op in ('attention_add','attention_focus_set'):
            task = self.board_task(ctx, agent, args['task'], uow, notes=False)
            if task.get('archived'):
                raise DomainError('validation_error', 'Todo requires an unarchived work item')
            if op == 'attention_add' and task.get('closed') and not self.task_membership(uow, agent, args['task']):
                raise DomainError('validation_error', 'A done or cancelled Task is not work to do; reopen it before adding it to Todo')
            if op == 'attention_focus_set':
                if agent != configured_ordubashy(uow) and args['focus'] != args['task']:
                    raise DomainError('validation_error', 'A worker sets its todo_focus on its exact Todo Task; use the same Task reference for focus and task')
                membership = self.task_membership(uow, agent, args['task'])
                if not membership or membership['task_created_at'] != task['created_at']: raise DomainError('not_found', 'Work item is not on Todo')
                if args['focus']['type'] == 'task' and task.get('status') == 'needs_input':
                    requests = task['input_requests']
                    waiting = ('a request you cannot read' if not requests or requests[0].get('unavailable')
                               else f'"{requests[0]["title"]}"')
                    if len(requests) > 1:
                        waiting += f' and {len(requests) - 1} more'
                    raise DomainError('validation_error', f"This Task needs input: it waits for the owner's answer on {waiting}. "
                                      'It can be worked on again when that is answered.')
                if not isinstance(args.get('intent', ''), str) or len(args.get('intent', '')) > 1000: raise DomainError('validation_error', 'Intent must contain at most 1000 characters')
                self.resolve(self.board_context(ctx, agent, uow), agent, args['focus'], uow)
                if args['focus']['type'] == 'workflow':
                    association = uow.connection.execute('SELECT work_task_json FROM attention_workflows WHERE agent_id=? AND run_id=?', (agent,args['focus']['id'])).fetchone()
                    if json.loads(association[0]) != args['task']: raise DomainError('validation_error', 'Workflow belongs to another work Task')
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
        if op == 'attention_workflow_update':
            row = uow.connection.execute('SELECT * FROM attention_workflows WHERE agent_id=? AND run_id=?', (agent,args['run_id'])).fetchone()
            if not row: raise DomainError('not_found', 'Workflow association is unavailable')
            self.board_task(ctx, agent, json.loads(row['work_task_json']), uow)
            if args['state'] == 'blocked' and (not args.get('blocker_key','').strip() or not args.get('reason','').strip()): raise DomainError('validation_error', 'Blocked requires a blocker key and reason')
            for ref in args.get('related_refs', []): self.resolve(self.board_context(ctx, agent, uow), agent, ref, uow)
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
        if status not in ('working', 'done'):
            return None
        with self.runtime.database.read() as uow:
            agent = ctx.principal_id
            if not enrolled_board(uow, agent):
                return None
            if status == 'working':
                key = 'attention-board-transition'
            else:
                state = self.state(uow, agent)
                ref = {'type': 'task', 'id': args.get('task_id'), 'project_id': ctx.project_id}
                key = ('attention-focus-transition' if state['focus_json']
                       and ref in (state['focus_json'], state['work_task_json']) else None)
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
        elif operation != 'attention_focus_set':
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
            uow.connection.execute("UPDATE attention_workflows SET detached_at=?,updated_at=?,revision=revision+1 WHERE agent_id=? AND detached_at IS NULL AND json_extract(work_task_json,'$.id')=? AND json_extract(work_task_json,'$.project_id') IS ?", (now,now,agent,ref['id'],ref['project_id']))
            if state['work_task_json'] == ref: self.clear_focus(uow,agent,'membership_removed')
            uow.connection.execute('UPDATE agent_attention SET revision=revision+1,updated_at=? WHERE agent_id=?',(now,agent))
            emit_event(uow,project_id=ref['project_id'],source_type='tasks',source_id=ref['id'],source_revision=task['revision'],actor_id=ctx.principal_id,event_type='attention_removed',summary='Removed from Attention board',required={agent})
            if agent in task_workers(task) and on_boards(task):
                # Leaving the board is giving the work up: the agent stops being a recorded worker of the Task.
                self.write_task(ctx, uow, ref, task['revision'], {'worker_ids': sorted(task_workers(task) - {agent})})
        elif op == 'attention_focus_clear': self.clear_focus(uow,agent,'explicit')
        elif op == 'attention_focus_set':
            self._set_focus(uow,agent,state,args,now)
            self.start_work(ctx,uow,args['task'])
        elif op == 'attention_workflow_update':
            row = uow.connection.execute('SELECT * FROM attention_workflows WHERE agent_id=? AND run_id=?',(agent,args['run_id'])).fetchone()
            mode = args['state']; key = args.get('blocker_key','').strip()
            since = (row['blocked_since'] if row['blocker_key'] == key and row['blocked_since'] else now) if mode == 'blocked' else None
            uow.connection.execute('UPDATE attention_workflows SET blocked_since=?,blocker_key=?,blocker_reason=?,resume_context=?,related_refs_json=?,detached_at=?,updated_at=?,revision=revision+1 WHERE agent_id=? AND run_id=?',
                (since,key if mode == 'blocked' else None,args.get('reason','').strip() if mode == 'blocked' else '',args.get('resume_context',row['resume_context']),json.dumps(args.get('related_refs',json.loads(row['related_refs_json']))),now if mode == 'detached' else row['detached_at'],now,agent,args['run_id']))
            current_workflow = state['focus_json'] == {'type':'workflow','id':args['run_id'],'project_id':None}
            episode_changed = row['blocked_since'] and (mode != 'blocked' or row['blocker_key'] != key)
            if episode_changed:
                uow.connection.execute("UPDATE attention_reminders SET state=CASE WHEN emission_started_at IS NOT NULL THEN 'uncertain' ELSE 'cancelled' END,updated_at=?,revision=revision+1 WHERE agent_id=? AND kind='workflow_detach' AND workflow_run_id=? AND blocked_since=? AND state IN ('pending','claimed')", (now,agent,args['run_id'],row['blocked_since']))
            if mode == 'detached' and current_workflow: self.clear_focus(uow,agent,'workflow_detached')
            else:
                self.ensure(uow,agent)
                uow.connection.execute('UPDATE agent_attention SET revision=revision+1,updated_at=? WHERE agent_id=?',(now,agent))
        if op == 'attention_add':
            return self.add_result(ctx,agent,args['task'],task,uow)
        if op == 'attention_remove':
            return {'agent_id': agent, 'membership_id': args['membership_id'],
                    'removed': True, 'revision': self.state(uow, agent)['revision']}
        # A mutation receipt confirms focus and revision; it does not rebuild the board.
        result = self.read(ctx,{'agent_id':agent,'projection':'focus'},uow)
        return result


def register_attention(runtime):
    existing = getattr(runtime.application, 'ordubashy_attention', None)
    return existing if existing is not None else Attention(runtime).register()
