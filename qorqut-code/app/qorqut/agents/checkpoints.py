"""Completion checks when an agent ends its turn; they never do the agent's project work."""

from dataclasses import replace
import hashlib
import json
import uuid

from qorqut_agentic.behavior import completion as completion_policy
from qorqut_agentic.behavior.completion import REVIEW
from qorqut_operations.application.plans import timestamp, utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.tasks import CLOSED_STATES

from qorqut.bootstrap.activity_hook import read_used, safe_path
from qorqut.composition.locations import agent_workspace_of

RUNTIMES = ('claude-code', 'codex')
# qorqut.extension_hooks.STOP_CODE; that module is imported only when an extension is in effect.
STOP_CODE = 'extension_stop'
_OPEN = "SELECT * FROM agent_checkpoint_findings WHERE agent_id=? AND state='open'"


def native_checkpoint(runtime, agent_id, session_id, registration_id=None):
    """The session's own observation file with its ``used`` operations and ``owner_turn``; None unless it is private,
    small and names exactly this session."""
    with runtime.database.read() as uow:
        if not uow.connection.execute('SELECT 1 FROM agent_profiles WHERE agent_id=?', (agent_id,)).fetchone():
            return None
    path = agent_workspace_of(runtime.paths, agent_id) / '.qorqut/activity' / f'{uuid.UUID(session_id)}.json'
    try:
        if not safe_path(path) or not path.is_file() or path.stat().st_size > 8192:
            return None
        value = json.loads(path.read_text())
        if ((value.get('agent_id'), value.get('session_id')) != (agent_id, session_id)
                or value.get('runtime') not in RUNTIMES
                or registration_id and value.get('registration_id') != registration_id):
            return None
        state = value.get('checkpoint', {})
        sequence = state.get('dirty_sequence')
        if (state.get('protocol') != 1 or any(str(uuid.UUID(state[key])) != state[key]
                                              for key in ('turn_id', 'root_turn_id'))
                or type(sequence) is not int or not 0 <= sequence < 2**63):
            return None
        turn = read_used(path.with_suffix('.used.json'))
        if turn.get('root_turn_id') != state['root_turn_id']:
            turn = {}  # An older root turn's record does not count.
        used = turn.get('used')
        return {**state, 'used': [name for name in used if isinstance(name, str)] if isinstance(used, list) else [],
                'owner_turn': turn.get('owner_turn') is True}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _by_key(rows):
    return {row['check_key']: dict(row) for row in rows}


class AgentCheckpoints:
    def __init__(self, runtime, *, clock=utc_clock):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock

    def _context(self, ctx, registration, session, uow):
        ctx = self.app.current_context(ctx, uow)
        if ctx.principal_kind != 'agent':
            raise DomainError('forbidden', 'Native checkpoints require an agent')
        agent = ctx.principal_id
        machine = uow.repository('machine_registrations').get(registration, required=True)
        row = uow.repository('agent_activity').get({'agent_id': agent, 'session_id': session}, required=True)
        if (machine['principal_id'] != agent or row['registration_id'] != registration
                or row['runtime'] not in RUNTIMES):
            raise DomainError('forbidden', 'Checkpoint session is not bound to this registration')
        owner = uow.connection.execute('SELECT consumer_id,generation FROM native_session_owners WHERE agent_id=?',
                                       (agent,)).fetchone()
        if owner and (owner['consumer_id'] != session or type(ctx.inbox_generation) is not int
                      or owner['generation'] != ctx.inbox_generation):
            raise DomainError('inbox_session_superseded', 'A newer session owns this agent inbox')
        return ctx, row

    def _work_problem(self, ctx, project, task_id, uow, say):
        try:
            self.runtime.activity.allowed(ctx, project, 'tasks_get', uow)
            task = uow.repository('tasks', project_id=project).get(task_id, required=True)
        except DomainError as exc:
            if exc.code not in ('forbidden', 'not_found', 'policy_denied', 'operation_unavailable'):
                raise
            return 'unavailable_work_reference', say('completion-unavailable-work')
        if task['archived'] or task['status'] in CLOSED_STATES:
            return 'finished_work_listed', say('completion-finished-work', TASK_ID=str(task_id))
        return None

    def _findings(self, ctx, row, native, uow, *, instructions):
        from qorqut.management.identity import configured_ordubashy
        coordinator = ctx.principal_id == configured_ordubashy(uow)
        say, issues = instructions.render, {}

        def issue(key, code, message, project_id=None, task_id=None):
            issues[key] = {'code': code, 'message': message, 'project_id': project_id, 'task_id': task_id}

        for item in () if coordinator else row['items_json'][:10]:
            task_id = item.get('task_id')
            if not task_id:
                continue
            project = item['project_id']
            if problem := self._work_problem(ctx, project, task_id, uow, say):
                digest = hashlib.sha256(json.dumps([project, task_id]).encode()).hexdigest()
                issue('task:' + digest, *problem, project, task_id)
        reviewed = (row['work_reviewed_turn'] == native['root_turn_id']
                    and row['work_reviewed_sequence'] >= native['dirty_sequence'])
        if completion_policy.review_required(coordinator=coordinator, dirty_sequence=native['dirty_sequence'],
                                             reviewed=reviewed):
            # Keyed by the root turn: one reminder, however often that turn stops and goes on.
            issue(f"{REVIEW}:{native['root_turn_id']}", 'work_review_missing', say('completion-records'),
                  ctx.project_id)
        inbox = getattr(self.app, 'inbox', None)
        # Ordubashy talks with the owner in the Chat itself.
        if not coordinator and inbox is not None and inbox.pending_owner_conversations(ctx, row['session_id'], uow):
            issue('owner-inbox', 'pending_owner_messages', say('completion-owner-inbox'))
        registry = getattr(self.runtime, 'extension_registry', None)
        if registry is not None:
            from qorqut import extension_hooks
            entries = extension_hooks.entries_for(registry, ctx.principal_id, 'stop', connection=uow.connection)
            if entries:
                issues.update(extension_hooks.stop_issues(entries, native, instructions))
        return issues, reviewed

    def check(self, ctx, registration_id, session_id, turn_id, *, allow_correction=False, claim_id=None,
              binding_generation=None):
        if binding_generation is not None:
            ctx = replace(ctx, inbox_session_id=session_id, inbox_generation=binding_generation)
        if type(allow_correction) is not bool:
            raise DomainError('validation_error', 'Invalid correction allowance')
        try:
            session_id, turn_id, registration_id = (str(uuid.UUID(value))
                                                    for value in (session_id, turn_id, registration_id))
            if allow_correction:
                claim_id = str(uuid.UUID(claim_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise DomainError('validation_error', 'Invalid checkpoint identity') from exc
        native = native_checkpoint(self.runtime, ctx.principal_id, session_id, registration_id)
        if not native or native['turn_id'] != turn_id:
            return {'state': 'unobserved', 'issues': [], 'correction': None}
        # Loaded before any record transaction opens; records and authority are read again inside the claim.
        instructions = self.app.policy.agent_resolver.require_agentic_view().runtime_instructions()

        def observed(ctx, uow):
            ctx, row = self._context(ctx, registration_id, session_id, uow)
            return (ctx, *self._findings(ctx, row, native, uow, instructions=instructions))

        with self.app.database.read() as uow:
            ctx, issues, reviewed = observed(ctx, uow)
            agent = ctx.principal_id
            saved = _by_key(uow.connection.execute(_OPEN, (agent,)))
            unclaimed = any(key not in saved or not saved[key]['claimed_at'] for key in issues)
            if (saved.keys() >= issues.keys() and not (allow_correction and unclaimed)
                    and not any(self._closes(key, issues, reviewed) for key in saved)):
                return self._result(issues, saved, [], 'checked', instructions=instructions)
        now = timestamp(self.clock)
        with self.runtime.activity.writer(), self.app.database.transaction() as uow:
            self.app.ensure_writes_open(uow)
            _, issues, reviewed = observed(ctx, uow)
            execute = uow.connection.execute
            saved = _by_key(execute('SELECT * FROM agent_checkpoint_findings WHERE agent_id=?', (agent,)))
            opened = {key for key, row in saved.items() if row['state'] == 'open'}
            if len(opened.union(issues)) > 100:
                return {'state': 'capacity', 'issues': [], 'correction': None}
            # Only resolved findings expire: an open one keeps suppressing its repetition.
            execute("DELETE FROM agent_checkpoint_findings WHERE agent_id=? AND state='resolved' "
                    "AND resolved_at < datetime(?, '-7 days')", (agent, now))
            for key in saved:
                if key in opened and self._closes(key, issues, reviewed):
                    execute("UPDATE agent_checkpoint_findings SET state='resolved',resolved_at=?,updated_at=? "
                            'WHERE agent_id=? AND check_key=?', (now, now, agent, key))
            claimed, noted = [], []
            for key, issue in issues.items():
                if key not in opened:
                    episode = saved[key]['episode'] + 1 if key in saved else 1
                    execute('INSERT INTO agent_checkpoint_findings(agent_id,check_key,code,project_id,task_id,'
                            "session_id,episode,state,message,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'open',?,?,?) "
                            'ON CONFLICT(agent_id,check_key) DO UPDATE SET code=excluded.code,'
                            'project_id=excluded.project_id,task_id=excluded.task_id,session_id=excluded.session_id,'
                            "episode=excluded.episode,state='open',message=excluded.message,"
                            'created_at=excluded.created_at,updated_at=excluded.updated_at,resolved_at=NULL,'
                            'claimed_at=NULL,claim_id=NULL',
                            (agent, key, issue['code'], issue['project_id'], issue['task_id'], session_id, episode,
                             issue['message'], now, now))
                if allow_correction and execute(
                        'UPDATE agent_checkpoint_findings SET claimed_at=?,claim_id=? WHERE agent_id=? AND check_key=? '
                        "AND state='open' AND claimed_at IS NULL", (now, claim_id, agent, key)).rowcount:
                    if issue['code'] == STOP_CODE:
                        noted.append(issue)
                    else:
                        claimed.append(issue['message'])
            noted.sort(key=lambda issue: bool(issue['spilled']))  # Those spilled to the file come last.
            answer = self._result(issues, _by_key(execute(_OPEN, (agent,))), claimed, 'checked',
                                  instructions=instructions, noted=noted)
            if noted:
                from qorqut import extension_hooks
                shown = answer.pop('notes_shown')
                extension_hooks.record(uow.connection, agent, 'stop', [
                    {'extension_id': issue['extension_id'], 'entry_id': issue['entry_id'], 'text': issue['text'],
                     'place': 'shown' if index < shown else 'rest_file'} for index, issue in enumerate(noted)],
                    at=now, session_id=session_id, turn_id=turn_id)
        rest = answer.pop('correction_rest', None)
        if rest:
            from qorqut.bootstrap.client import write_text_private
            write_text_private(agent_workspace_of(self.runtime.paths, agent) / rest['path'], rest['text'])
        return answer

    _closes = staticmethod(completion_policy.closes)

    @staticmethod
    def _result(issues, saved, claimed, state, *, instructions, noted=()):
        extra = {}
        if noted:
            from qorqut import extension_hooks
            notes, spilled = ([(issue['extension_name'], issue['text']) for issue in noted
                               if bool(issue['spilled']) is group] for group in (False, True))
            extra = {'notes': notes, 'spilled': spilled, 'rest_file': extension_hooks.REST_FILE.format(point='stop')}
        return completion_policy.result(instructions, issues, saved, claimed, state, **extra)

    def summary(self, ctx, agent_id, session, uow):
        activity, visible = self.runtime.activity, []
        scopes = activity.scopes(ctx, uow)
        for row in uow.connection.execute(_OPEN + ' LIMIT 101', (agent_id,)):
            if row['check_key'] == 'owner-inbox':
                from qorqut.management.identity import installation_owner
                if ctx.principal_kind != 'human' or ctx.principal_id != installation_owner(uow):
                    continue
            if row['project_id'] not in scopes:
                continue
            try:
                for operation in ('agents_activity_list', *(('tasks_get',) if row['task_id'] else ())):
                    activity.allowed(ctx, row['project_id'], operation, uow)
            except DomainError:
                continue
            visible.append({'code': row['code'], 'message': row['message'],
                            'correction_attempted': bool(row['claimed_at'])})
        return {'state': session['checkpoint_state'], 'last_checked_at': session['checkpoint_checked_at'],
                'outstanding_count': len(visible), 'issues': visible[:10]}
