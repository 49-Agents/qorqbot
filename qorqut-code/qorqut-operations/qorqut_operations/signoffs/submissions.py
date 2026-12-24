"""Authenticated, immutable owner inputs; evidence, never execution authority.

Delivery and resumable handling are separate from the envelope and Task closure.
The existing inbox is the only publication/wake path.
"""
from datetime import datetime, timedelta, timezone
import json

from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, canonical_hash, new_id, plain
from qorqut_operations.storage.specs import TableSpec
from qorqut_operations.discussion.threads import read_attribution
from qorqut_operations.project_lifecycle import owner_may_act
from .lookup import LOCATED
from .prefix import SIGNOFF_ID, complete_signoff_id

TABLES = {
    'signoff_submissions': TableSpec(('id',), mutable=False, revision_column=None),
    'signoff_submission_state': TableSpec(('submission_id',), revision_column=None),
}
SCHEMA = (
    """CREATE TABLE signoff_submissions (
    id TEXT PRIMARY KEY, signoff_id TEXT NOT NULL REFERENCES signoffs(id),
    submission_version INTEGER NOT NULL CHECK(submission_version>0),
    principal_id TEXT NOT NULL REFERENCES principals(id),
    principal_kind TEXT NOT NULL CHECK(principal_kind='human'),
    principal_role TEXT NOT NULL CHECK(principal_role IN ('owner','project_owner')),
    channel TEXT NOT NULL, request_id TEXT NOT NULL, created_at TEXT NOT NULL,
    input_kind TEXT NOT NULL CHECK(input_kind IN ('response','decision','comment')),
    proposal_revision INTEGER NOT NULL, status_revision INTEGER NOT NULL,
    payload_hash TEXT NOT NULL, draft_revision INTEGER,
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    proposal_json TEXT NOT NULL CHECK(json_valid(proposal_json)),
    decision_json TEXT NOT NULL CHECK(json_valid(decision_json)),
    UNIQUE(signoff_id,submission_version))""",
    """CREATE TRIGGER signoff_submissions_no_update BEFORE UPDATE ON signoff_submissions
    BEGIN SELECT RAISE(ABORT,'Signoff submissions are immutable'); END""",
    """CREATE TRIGGER signoff_submissions_no_delete BEFORE DELETE ON signoff_submissions
    BEGIN SELECT RAISE(ABORT,'Signoff submissions are immutable'); END""",
    """CREATE TABLE signoff_submission_state (
    submission_id TEXT PRIMARY KEY REFERENCES signoff_submissions(id),
    event_id INTEGER UNIQUE REFERENCES inbox_events(id), published_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','processing','blocked','handled')),
    generation INTEGER NOT NULL DEFAULT 0 CHECK(generation>=0),
    claimed_by TEXT REFERENCES principals(id), lease_until TEXT, handler_version TEXT,
    clauses_json TEXT CHECK(clauses_json IS NULL OR json_valid(clauses_json)),
    dispositions_json TEXT CHECK(dispositions_json IS NULL OR json_valid(dispositions_json)),
    last_attempt_at TEXT, handled_at TEXT, blocker TEXT)""",
    "CREATE INDEX signoff_submission_pending ON signoff_submission_state(event_id,status)",
)


class Submissions:
    def __init__(self, service):
        self.service = service

    @staticmethod
    def owner_role(ctx, row, uow):
        installation = uow.repository('installation').get('service')
        owner = installation and ctx.principal_id == installation['owner_principal_id']
        project_owner = row['review_project_id'] is not None and owner_may_act(uow.connection, ctx.principal_id, row['review_project_id'])
        return ('owner' if owner else 'project_owner') if ctx.principal_kind == 'human' and (owner or project_owner) else None

    @staticmethod
    def input_key(payload):
        # Selection order and question presentation order are not distinct intent.
        # Text, field values, explicit statuses and other submitted fields remain exact.
        value = dict(payload)
        if isinstance(value.get('selected_choices'), list):
            value['selected_choices'] = sorted(value['selected_choices'])
        if isinstance(value.get('answers'), list):
            value['answers'] = sorted(({**answer, 'selected_choices': sorted(answer.get('selected_choices', []))}
                for answer in value['answers']), key=lambda answer: answer['question_id'])
        return canonical_hash(value)

    def capture(self, ctx, row, payload, decision, uow, *, kind='response'):
        role = self.owner_role(ctx, row, uow)
        if role is None:
            raise DomainError('forbidden', 'Canonical owner input requires the authenticated owner')
        identity = new_id()
        version = uow.connection.execute('SELECT COALESCE(max(submission_version),0)+1 FROM signoff_submissions WHERE signoff_id=?',
                                         (row['id'],)).fetchone()[0]
        proposal = {key: row.get(key) for key in ('review_project_id', 'proposer_agent_id', 'proposer_principal_id',
            'operation_name', 'proposal_revision', 'status_revision', 'payload_hash', 'preview_json', 'request_key',
            'affected_scope_json', 'supersedes_id')}
        decision = {**decision, 'submission_id': identity}
        uow.connection.execute('INSERT INTO signoff_submissions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (identity, row['id'], version, ctx.principal_id, 'human', role, ctx.source, ctx.request_id,
             self.service.clock(), kind, row['proposal_revision'], row['status_revision'], row['payload_hash'],
             decision.get('draft_revision'), json.dumps(payload), json.dumps(proposal), json.dumps(decision)))
        uow.connection.execute('INSERT INTO signoff_submission_state(submission_id) VALUES(?)', (identity,))
        if self.blank({'input_kind':kind,'payload':payload,'proposal':proposal}):
            # A semantically empty acknowledgement has no follow-up interpretation to do.
            uow.connection.execute("UPDATE signoff_submission_state SET status='handled',clauses_json='[]',"
                "dispositions_json='[]',handled_at=?,handler_version='blank-ack-v1' WHERE submission_id=?",
                (self.service.clock(),identity))
        return decision

    @staticmethod
    def view(row, uow, submission_id=None):
        record = uow.connection.execute('SELECT * FROM signoff_submissions WHERE signoff_id=? ' +
            ('AND id=?' if submission_id else 'ORDER BY submission_version DESC LIMIT 1'),
            (row['id'], submission_id) if submission_id else (row['id'],)).fetchone()
        if record is None:
            if submission_id:
                raise DomainError('not_found', 'Submission is unavailable on this Signoff')
            return None
        value = dict(record)
        for name in ('payload', 'proposal', 'decision'):
            value[name] = json.loads(value.pop(name + '_json'))
        state = dict(uow.connection.execute('SELECT * FROM signoff_submission_state WHERE submission_id=?', (record['id'],)).fetchone())
        for name in ('clauses', 'dispositions'):
            state[name] = json.loads(state.pop(name + '_json') or 'null')
        return {'schema_version': 1, **value, 'processing': state}

    def descriptors(self):
        common = dict(supports_signoff=False, scope_kinds=frozenset({'project','global'}),
            locate_scope=self.service.lookup, global_capability='read_global_context',
            resolve_namespace=lambda c,a:'global' if a.get('scope')=='global' else 'project:'+(c.project_id or ''))
        fields = {'scope': {'enum': ['project','global']}, 'signoff_id': SIGNOFF_ID,
                  'submission_id': {'type':'string', 'minLength':1, 'maxLength':200}}
        clause = schema({'kind': {'enum':['request','question','informational']},
                         'text': {'type':'string','minLength':1,'maxLength':8000}}, ('kind','text'))
        ref = schema({'type': {'enum':list(self.service.ports.references.targets)},
                      'id': {'type':'string','minLength':1,'maxLength':200}}, ('type','id'))
        disposition = schema({'clause_id': {'type':'string','minLength':1,'maxLength':200},
            'kind': {'enum':['tracked','answered','waiting','no_action']}, 'ref':ref,
            'reply_id': {'type':'string','minLength':1,'maxLength':200},
            'reason': {'type':'string','minLength':1,'maxLength':2000}}, ('clause_id','kind'))
        specs = {
            'signoffs_submission_claim': ({'handler_version': {'type':'string','minLength':1,'maxLength':200},
                'lease_seconds': {'type':'integer','minimum':1,'maximum':900}}, ('handler_version',)),
            'signoffs_submission_resolve': ({'generation': {'type':'integer','minimum':1},
                'clauses': {'type':'array','maxItems':100,'items':clause}}, ('generation','clauses')),
            'signoffs_submission_handle': ({'generation': {'type':'integer','minimum':1},
                'dispositions': {'type':'array','maxItems':100,'items':disposition}}, ('generation','dispositions')),
            'signoffs_submission_block': ({'generation': {'type':'integer','minimum':1},
                'reason': {'type':'string','minLength':1,'maxLength':2000}}, ('generation','reason')),
        }
        return tuple(OperationDescriptor(name, schema({**fields,**more}, ('signoff_id','submission_id',*required)),
            **common, complete_references=complete_signoff_id(name),
            description='Process canonical owner input; this records intake only and never grants execution authority. '+LOCATED,
            prepare=lambda c,a,o,u,op=name:self.prepare(op,c,a,u), apply=self.apply, replay_validator=self.validate_replay)
            for name,(more,required) in specs.items())

    def context(self, ctx, args, uow):
        ctx,row = self.service.notes.context(ctx,args,uow)
        if ctx.principal_kind != 'agent':
            raise DomainError('forbidden', 'Only a current inbox recipient may handle a submission')
        submission = self.view(row,uow,args['submission_id'])
        state = submission['processing']
        if state['event_id'] is None or not uow.connection.execute(
                'SELECT 1 FROM inbox_deliveries WHERE event_id=? AND agent_id=?', (state['event_id'],ctx.principal_id)).fetchone():
            raise DomainError('forbidden', 'Only a current inbox recipient may handle a submission')
        return ctx,submission

    def validate_replay(self, ctx, args, result, uow):
        # Receipts contain the full owner input; cached success never bypasses current access.
        self.context(ctx,args,uow)

    def prepare(self, operation, ctx, args, uow):
        ctx,_ = self.context(ctx,args,uow)
        return PlanBuilder(ctx, operation, args, 'Handle owner submission',
            namespace='project:'+ctx.project_id if ctx.project_id else 'global').build()

    @staticmethod
    def blank(submission):
        payload = submission['payload']
        return (submission['input_kind']=='response' and
            (submission['proposal'].get('preview_json') or {}).get('input',{}).get('kind')=='acknowledge' and
            not payload.get('notes','').strip() and not payload.get('selected_choices') and not payload.get('answers'))

    @staticmethod
    def require_claim(ctx, submission, generation, now):
        state = submission['processing']
        if (state['status']!='processing' or state['claimed_by']!=ctx.principal_id or
                state['generation']!=generation or not state['lease_until'] or state['lease_until']<=now):
            raise DomainError('stale_submission_claim','Claim expired or was superseded; stale handlers cannot write')

    @staticmethod
    def require_reply(ctx, submission, disposition, uow):
        reference, reply_id = disposition['ref'], disposition.get('reply_id')
        if not reply_id:
            raise DomainError('validation_error','Answered clauses need the exact owner-visible reply ID')
        if reference['type']=='task':
            reply = uow.connection.execute("SELECT created_at,recorder_id AS author FROM thread_messages WHERE project_id IS ? "
                "AND item_type='task' AND item_id=? AND id=? AND kind='comment' "
                "AND json_extract(attribution_json,'$.audience')='owner' "
                "AND json_extract(attribution_json,'$.kind')='self'",
                (ctx.project_id,reference['id'],reply_id)).fetchone()
        else:
            if reference['id']!=submission['signoff_id']:
                raise DomainError('validation_error','A Signoff answer must be on the original input card')
            reply = uow.connection.execute('SELECT created_at,created_by AS author FROM signoff_notes WHERE signoff_id=? AND id=?',
                                           (reference['id'],reply_id)).fetchone()
            if reply:
                attribution = read_attribution(uow,'signoff',reply_id,reply['author'])
                if attribution['attribution'].get('kind')!='self' or attribution['author_id']!=reply['author']:
                    raise DomainError('validation_error','A relayed statement is not an answer authored for the owner')
        if not reply or reply['author']==submission['principal_id'] or reply['created_at']<submission['created_at']:
            raise DomainError('validation_error','Reply is not a linked owner-visible answer to this submission')
        actor = uow.repository('principals').get(reply['author'])
        if not actor or actor['kind']!='agent':
            raise DomainError('validation_error','The linked reply must be authored by an agent, not relayed owner input')

    def apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx,submission = self.context(ctx,args,uow)
        state, now = submission['processing'], self.service.clock()
        identity = submission['id']
        if state['status']=='handled':
            raise DomainError('invalid_transition','Submission is already handled')
        operation = plan.operation_name
        if operation=='signoffs_submission_claim':
            if state['lease_until'] and state['lease_until']>now and state['status']=='processing':
                raise DomainError('submission_claimed','A live handler owns this submission')
            until = (datetime.fromisoformat(now.replace('Z','+00:00')) + timedelta(seconds=args.get('lease_seconds',300)))
            until = until.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00','Z')
            uow.connection.execute("UPDATE signoff_submission_state SET status='processing',generation=generation+1,"
                "claimed_by=?,lease_until=?,handler_version=?,last_attempt_at=?,blocker=NULL WHERE submission_id=?",
                (ctx.principal_id,until,args['handler_version'],now,identity))
        else:
            self.require_claim(ctx,submission,args['generation'],now)
            if operation=='signoffs_submission_resolve':
                clauses = args['clauses']
                if not clauses and not self.blank(submission):
                    raise DomainError('validation_error','Only a genuinely blank acknowledgement has no clauses')
                persisted = [{**clause, 'id':identity+':'+str(index),
                    'followup_key':identity+':'+str(index)} for index,clause in enumerate(clauses)]
                if state['clauses'] is not None and state['clauses']!=persisted:
                    raise DomainError('idempotency_conflict','Persisted interpretation cannot be replaced on retry')
                uow.connection.execute('UPDATE signoff_submission_state SET clauses_json=? WHERE submission_id=?',
                                       (json.dumps(persisted),identity))
            elif operation=='signoffs_submission_block':
                uow.connection.execute("UPDATE signoff_submission_state SET status='blocked',blocker=?,lease_until=NULL WHERE submission_id=?",
                                       (args['reason'],identity))
            else:
                clauses, dispositions = state['clauses'], args['dispositions']
                if clauses is None:
                    raise DomainError('submission_unresolved','Persist the complete interpreted clause set first')
                by_id = {d['clause_id']:d for d in dispositions}
                if len(by_id)!=len(dispositions) or set(by_id)!={c['id'] for c in clauses}:
                    raise DomainError('submission_unresolved','Every persisted clause needs exactly one disposition')
                self.service.submission_tasks.validate_dispositions(submission,dispositions,uow)
                for clause in clauses:
                    disposition = by_id[clause['id']]
                    kind, reference = disposition['kind'], disposition.get('ref')
                    if kind=='no_action':
                        if clause['kind']!='informational' or not disposition.get('reason') or reference:
                            raise DomainError('validation_error','No-action disposition needs an informational clause and reason')
                    else:
                        if not reference or (kind=='tracked' and reference['type']!='task') or (kind=='waiting' and reference['type']!='signoff'):
                            raise DomainError('validation_error','Link tracked work to a Task and waiting work to a Signoff')
                        self.service.notes.references(ctx,[reference],uow)
                        if kind=='answered':
                            self.require_reply(ctx,submission,disposition,uow)
                        elif kind=='waiting':
                            target = self.service._row(ctx,reference['id'],uow)
                            if target['state']!='pending' or target['superseded_by_id'] or target['id']==submission['signoff_id']:
                                raise DomainError('validation_error','Waiting needs a distinct unresolved Signoff')
                uow.connection.execute("UPDATE signoff_submission_state SET status='handled',dispositions_json=?,handled_at=?,lease_until=NULL WHERE submission_id=?",
                                       (json.dumps(dispositions),now,identity))
                # Receipt can arrive before handling. Until now acknowledged_at stayed NULL
                # so the ordinary inbox nudge backend could still discover unfinished work.
                uow.connection.execute('UPDATE inbox_deliveries SET acknowledged_at=? WHERE event_id=? '
                    'AND acknowledged_at IS NULL AND outcome IS NOT NULL',(now,state['event_id']))
        return {'submission':self.view({'id':submission['signoff_id']},uow,identity)}
