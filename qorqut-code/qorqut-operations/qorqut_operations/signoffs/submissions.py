"""Authenticated, immutable owner inputs; evidence, never execution authority.

Delivery and resumable handling are separate from the envelope and Task closure.
The existing inbox is the only publication path; a real submission also ends the wait of the Tasks the card is linked
to (``task_wakes``).
"""
from collections import defaultdict
from datetime import datetime, timedelta
import json

from qorqut_operations.application.plans import PlanBuilder, UUID, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, canonical_hash, new_id, plain
from qorqut_operations.local_time import utc_text
from qorqut_operations.storage.specs import TableSpec
from qorqut_operations.discussion.threads import read_attribution
from qorqut_operations.project_lifecycle import owner_may_act
from .dependencies import REOPENED
from .lookup import LOCATED
from .prefix import SIGNOFF_ID, complete_signoff_id
from .task_links import linked_task

TABLES = {
    'signoff_submissions': TableSpec(('id',), mutable=False, revision_column=None),
    'signoff_submission_state': TableSpec(('submission_id',), revision_column=None),
}
CLAUSE_KINDS = ('request','question','informational')
CLAUSE_TEXT_LIMIT = 8000
CLAUSE_LIMIT = 100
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
        else:
            # Real owner input is the event the Tasks linked to this card wait for (see ``task_wakes``).
            self.service.task_wakes.wake(ctx, row, uow)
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
                  'submission_id': UUID}
        clause = schema({'kind': {'enum':list(CLAUSE_KINDS)},
                         'text': {'type':'string','minLength':1,'maxLength':CLAUSE_TEXT_LIMIT}}, ('kind','text'))
        ref = schema({'type': {'enum':list(self.service.ports.references.targets)},
                      'id': {'type':'string','minLength':1,'maxLength':200}}, ('type','id'))
        disposition = schema({
            'clause_id': {'type':'string','minLength':1,'maxLength':200,
                'description':'Use each persisted ID from signoffs_submission_resolve exactly once.'},
            'kind': {'enum':['tracked','answered','waiting','no_action'],
                'description':'For tracked, run signoffs_submission_track first. Use only clause_id, kind and ref.'},
            'ref': {**ref, 'description':'tracked: type=task, id=followup.task_id. waiting: another pending, unsuperseded Signoff. '
                'answered: Task or Signoff containing the answer. no_action: omit.'},
            'reply_id': {'type':'string','minLength':1,'maxLength':200,
                'description':'Required for answered: exact agent-authored, owner-visible reply at or after submission. '
                    'Use the Task comment ID, a note ID on the referenced Signoff, or a different to-read card ID '
                    'as both ref.id and reply_id.'},
            'reason': {'type':'string','minLength':1,'maxLength':2000,
                'description':'Required for no_action, only for an informational clause. Explain why no work is needed.'}
        }, ('clause_id','kind'))
        descriptions = {
            'signoffs_submission_claim': 'Lease a pending or blocked submission or take over an expired claim. '
                'Use the returned generation for subsequent calls.',
            'signoffs_submission_resolve': 'Persist the complete clause set under the current claim. '
                'On retry submit the identical ordered kind and text values. Returned clause IDs go to '
                'signoffs_submission_track and signoffs_submission_handle, not into resolve.',
            'signoffs_submission_handle': 'After signoffs_submission_resolve, account for every clause at once. '
                'Call signoffs_submission_track first for tracked work. Correctable clause errors are grouped; '
                'an authorization failure stops validation. Handling does not close the linked Tasks.',
            'signoffs_submission_block': 'Record why handling cannot continue. Release the claim without clearing the submission.',
        }
        specs = {
            'signoffs_submission_claim': ({'handler_version': {'type':'string','minLength':1,'maxLength':200},
                'lease_seconds': {'type':'integer','minimum':1,'maximum':900}}, ('handler_version',)),
            'signoffs_submission_resolve': ({'generation': {'type':'integer','minimum':1},
                'clauses': {'type':'array','maxItems':CLAUSE_LIMIT,'items':clause}}, ('generation','clauses')),
            'signoffs_submission_handle': ({'generation': {'type':'integer','minimum':1},
                'dispositions': {'type':'array','maxItems':100,'items':disposition}}, ('generation','dispositions')),
            'signoffs_submission_block': ({'generation': {'type':'integer','minimum':1},
                'reason': {'type':'string','minLength':1,'maxLength':2000}}, ('generation','reason')),
        }
        return tuple(OperationDescriptor(name, schema({**fields,**more}, ('signoff_id','submission_id',*required)),
            **common, complete_references=complete_signoff_id(name),
            description=descriptions[name]+(' For an owner submission in your inbox, use inbox_resolve instead; '
                'these operations are for cases it does not cover.' if name != 'signoffs_submission_block' else '')
                +' Intake never grants execution authority. '+LOCATED,
            describe_refusal=self.disposition_refusal if name=='signoffs_submission_handle' else None,
            prepare=lambda c,a,o,u,op=name:self.prepare(op,c,a,u), apply=self.apply, replay_validator=self.validate_replay)
            for name,(more,required) in specs.items())

    @staticmethod
    def disposition_refusal(_args, fields):
        # Schema errors precede authorization. Only refer to input positions, never look up a submission here.
        if any(path == 'dispositions' or path.startswith('dispositions.') for path in fields):
            return ('Correct the clause fields in field_errors (dispositions indexes start at 0). '
                    'Use one clause_id from signoffs_submission_resolve per entry and supply the fields for its kind.')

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
            raise DomainError('stale_submission_claim','generation: the claim expired or was superseded. '
                              'Wait for a valid signoffs_submission_claim and use its generation')

    def require_reply(self, ctx, submission, disposition, uow):
        reference, reply_id = disposition['ref'], disposition.get('reply_id')
        if not reply_id:
            raise DomainError('validation_error','reply_id: supply the exact owner-visible answer ID on ref')
        if reference['type']=='task':
            target = linked_task(self.service.app,ctx,reference['id'],uow,submission_id=submission.get('id'))
            reply = uow.connection.execute("SELECT created_at,recorder_id AS author FROM thread_messages WHERE project_id IS ? "
                "AND item_type='task' AND item_id=? AND id=? AND kind='comment' "
                "AND json_extract(attribution_json,'$.audience')='owner' "
                "AND json_extract(attribution_json,'$.kind')='self'",
                (target.ctx.project_id,target.task_id,reply_id)).fetchone()
        elif reference['type']=='signoff' and reply_id==reference['id']:
            if reference['id']==submission['signoff_id']:
                raise DomainError('validation_error','reply_id: the source card itself cannot answer; use an agent note '
                                  'on the referenced Signoff or a different to-read card as both ref.id and reply_id')
            reply = uow.connection.execute("SELECT created_at,proposer_principal_id AS author,"
                "json_extract(preview_json,'$.input.kind') AS input_kind FROM signoffs WHERE id=?",
                (reference['id'],)).fetchone()
            if not reply or reply['input_kind']!='acknowledge':
                raise DomainError('validation_error','reply_id: use the ID of an agent note on ref or link a '
                                  'different to-read card as both ref.id and reply_id')
        elif reference['type']=='signoff':
            reply = uow.connection.execute('SELECT created_at,created_by AS author FROM signoff_notes WHERE signoff_id=? AND id=?',
                                           (reference['id'],reply_id)).fetchone()
            if reply:
                attribution = read_attribution(uow,'signoff',reply_id,reply['author'])
                if attribution['attribution'].get('kind')!='self' or attribution['author_id']!=reply['author']:
                    raise DomainError('validation_error','reply_id: replace the relay with an agent-authored answer on ref')
        else:
            raise DomainError('validation_error','ref.type: link the Signoff or Task containing the answer')
        if not reply or reply['author']==submission['principal_id'] or reply['created_at']<submission['created_at']:
            raise DomainError('validation_error','reply_id: link an owner-visible agent answer on ref at or after submission')
        actor = uow.repository('principals').get(reply['author'])
        if not actor or actor['kind']!='agent':
            raise DomainError('validation_error','reply_id: link an answer authored by an agent, not owner input')

    def validate_disposition(self, ctx, submission, clause, disposition, uow):
        self.service.submission_tasks.validate_disposition(submission['id'], clause, disposition, uow)
        kind, ref = disposition['kind'], disposition.get('ref')
        if kind == 'no_action':
            faults = []
            if clause['kind'] != 'informational':
                faults.append('kind: no_action is only for informational clauses; account for the request or question '
                              'with tracked, answered or waiting')
            else:
                if not disposition.get('reason'):
                    faults.append('reason: explain why no action is needed')
                if ref:
                    faults.append('ref: omit it for no_action')
            if faults:
                raise DomainError('validation_error', '; '.join(faults))
            return
        if kind == 'waiting' and (not ref or ref['type'] != 'signoff'):
            raise DomainError('validation_error', 'ref: link a different pending Signoff with type=signoff and its id')
        if kind == 'answered' and not ref:
            raise DomainError('validation_error', 'ref: link the Task or Signoff containing the answer (type and id); '
                              'supply the exact owner-visible reply_id')
        # Tracked work already has an exact, source-bound Task ref. Check access before inspecting any reply. A Task may be in
        # another scope where the caller may link it (``linked_task``); the stored ref then holds its stored id.
        if ref is not None and ref['type'] == 'task':
            target = linked_task(self.service.app, ctx, ref['id'], uow, submission_id=submission['id'])
            target.read(uow)
            disposition['ref'] = {'type': 'task', 'id': target.task_id}
        else:
            self.service.notes.references(ctx, [ref], uow)
        if kind == 'answered':
            self.require_reply(ctx, submission, disposition, uow)
        elif kind == 'waiting':
            target = self.service._row(ctx, ref['id'], uow)
            if target['state'] != 'pending' or target['superseded_by_id'] or target['id'] == submission['signoff_id']:
                raise DomainError('validation_error', 'ref.id: use a different pending, unsuperseded Signoff')

    def validate_dispositions(self, ctx, submission, dispositions, uow):
        """Group correctable clauses before writing. Stop at any authorization denial; never echo untrusted ids or text."""
        clauses = submission['processing']['clauses']
        if clauses is None:
            raise DomainError('submission_unresolved', 'clauses: run signoffs_submission_resolve with every point first')
        # A decision accepted earlier stays as it was: after a missed clause is appended or a waited-on target ends, only
        # new and reopened clauses are judged again. Tracked entries are written by signoffs_submission_track before the
        # first handle, so they are always judged against their binding instead.
        # Where a record says its lasting rule went (``inbox_resolve``) is kept by ``finish`` and is not sent back here.
        accepted = {entry['clause_id']: {key: value for key, value in entry.items() if key != 'rule'}
                    for entry in submission['processing']['dispositions'] or []
                    if entry['kind'] not in (REOPENED, 'tracked')}
        by_id = {clause['id']: [] for clause in clauses}
        unknown = []
        for index, disposition in enumerate(dispositions):
            if disposition['clause_id'] not in by_id:
                unknown.append(str(index))
            else:
                by_id[disposition['clause_id']].append(disposition)
        # Group repeated guidance to keep even a full page of identical errors readable.
        faults = defaultdict(list)
        code = 'submission_unresolved' if unknown else None
        for clause in clauses:
            identity = clause['id']
            entries = by_id[identity]
            if len(entries) != 1:
                code = 'submission_unresolved'
                action = 'remove duplicates' if entries else 'add the missing disposition'
                faults['clause_id: ' + action + '; supply exactly one disposition'].append(identity)
                continue
            try:
                if identity in accepted:
                    if entries[0] != accepted[identity]:
                        # Not an input slip to group with the others: the earlier decision stands. Raised as is below.
                        raise DomainError('idempotency_conflict', f'Clause {identity}: a disposition accepted earlier '
                                          'cannot be changed; send it again exactly as stored (signoffs_get shows it)')
                    # Judged when it was first accepted; only its Task binding is checked again.
                    self.service.submission_tasks.validate_disposition(submission['id'], clause, entries[0], uow)
                else:
                    self.validate_disposition(ctx, submission, clause, entries[0], uow)
            except DomainError as error:
                if error.code in ('forbidden', 'policy_denied', 'record_moved'):
                    # No lookups after denied access, and do not disclose the other clauses' evidence in this refusal.
                    raise DomainError(error.code, f'Clause {identity}: ref: check access and scope before retrying. '
                                      + error.message, retryable=error.retryable, field_errors=error.field_errors,
                                      current_revision=error.current_revision, details=error.details) from error
                if error.code not in ('submission_unresolved', 'validation_error', 'not_found'):
                    # Infrastructure failures are not input errors.
                    raise
                if code is None or error.code == 'submission_unresolved':
                    code = error.code
                message = ('ref.id: verify the target is readable in this scope' if error.code == 'not_found'
                           else error.message)
                faults[message].append(identity)
        if code:
            lines = [f"Clause {ids[0]}: {message}" if len(ids) == 1 else f"{message} (Clauses: {', '.join(ids)})"
                     for message, ids in faults.items()]
            if unknown:
                lines.append(f"dispositions indexes {', '.join(unknown)} (zero-based): unknown clause_id; "
                             "use only IDs returned by signoffs_submission_resolve")
            raise DomainError(code, '\n'.join(lines))

    @staticmethod
    def numbered(identity, clauses, start=0):
        return [{**clause, 'id':identity+':'+str(index), 'followup_key':identity+':'+str(index)}
                for index,clause in enumerate(clauses,start)]

    def append_clauses(self, ctx, submission, clauses, uow):
        """Add missed clauses after the persisted ones and return the persisted clause for each given one.

        Takes what context() returned, so the recipient check has run. Nothing persisted is renumbered or
        replaced. A handled submission that gains a clause is pending again.
        """
        for clause in clauses:
            if (set(clause)!={'kind','text'} or clause['kind'] not in CLAUSE_KINDS or
                    not isinstance(clause['text'],str) or not 1<=len(clause['text'])<=CLAUSE_TEXT_LIMIT):
                raise DomainError('validation_error','Each clause needs a known kind and a bounded text')
        identity = submission['id']
        # Read again: an earlier append in this transaction may have changed what the caller holds.
        submission = self.view({'id':submission['signoff_id']},uow,identity)
        state = submission['processing']
        unresolved = state['clauses'] is None
        if unresolved or state['status']=='processing':
            self.require_claim(ctx,submission,state['generation'],self.service.clock())
        if unresolved and not clauses:
            raise DomainError('validation_error','The first clause set cannot be empty')
        persisted = list(state['clauses'] or [])
        saved = {}
        for clause in persisted:
            saved.setdefault((clause['kind'],clause['text']),clause)
        new = [{'kind':kind,'text':text} for kind,text in
               dict.fromkeys((clause['kind'],clause['text']) for clause in clauses) if (kind,text) not in saved]
        # One handle call carries a disposition for every clause, so the whole set keeps resolve's bound.
        if len(persisted)+len(new)>CLAUSE_LIMIT:
            raise DomainError('validation_error','A submission holds at most %d clauses' % CLAUSE_LIMIT)
        if new:
            for clause in self.numbered(identity,new,len(persisted)):
                persisted.append(clause)
                saved[clause['kind'],clause['text']] = clause
            uow.connection.execute('UPDATE signoff_submission_state SET clauses_json=? WHERE submission_id=?',
                                   (json.dumps(persisted),identity))
            if state['status']=='handled':
                uow.connection.execute("UPDATE signoff_submission_state SET status='pending',handled_at=NULL,"
                    "claimed_by=NULL,lease_until=NULL,blocker=NULL WHERE submission_id=?",(identity,))
        return [saved[clause['kind'],clause['text']] for clause in clauses]

    def claim(self, ctx, submission, handler_version, lease_seconds, uow):
        """Take the submission, or an expired claim of it, under the next generation."""
        state, now = submission['processing'], self.service.clock()
        if state['lease_until'] and state['lease_until']>now and state['status']=='processing':
            raise DomainError('submission_claimed','A live handler owns this submission; wait for lease_until',
                              retryable=True)
        until = utc_text(datetime.fromisoformat(now.replace('Z','+00:00')) + timedelta(seconds=lease_seconds))
        uow.connection.execute("UPDATE signoff_submission_state SET status='processing',generation=generation+1,"
            "claimed_by=?,lease_until=?,handler_version=?,last_attempt_at=?,blocker=NULL WHERE submission_id=?",
            (ctx.principal_id,until,handler_version,now,submission['id']))

    @staticmethod
    def release(submission, uow):
        """Give an unfinished submission back, so the next call need not wait for the lease to end."""
        uow.connection.execute("UPDATE signoff_submission_state SET status='pending',claimed_by=NULL,lease_until=NULL "
            "WHERE submission_id=? AND status='processing'",(submission['id'],))

    @staticmethod
    def record_disposition(submission_id, disposition, uow):
        """Store one clause's disposition. It replaces a reopened marker, which is not a decision, and nothing else."""
        stored = json.loads(uow.connection.execute('SELECT dispositions_json FROM signoff_submission_state '
            'WHERE submission_id=?',(submission_id,)).fetchone()[0] or '[]')
        kept = [d for d in stored if d['clause_id']!=disposition['clause_id'] or d['kind']!=REOPENED]
        prior = next((d for d in kept if d['clause_id']==disposition['clause_id']),None)
        if prior and prior!=disposition:
            raise DomainError('idempotency_conflict','The clause already has a different disposition')
        uow.connection.execute('UPDATE signoff_submission_state SET dispositions_json=? WHERE submission_id=?',
            (json.dumps(kept if prior else [*kept,disposition]),submission_id))

    def finish(self, submission, dispositions, uow):
        """The one handled step: the dispositions, the state and the received deliveries together."""
        now = self.service.clock()
        rules = {entry['clause_id']: entry['rule'] for entry in submission['processing']['dispositions'] or []
                 if 'rule' in entry}
        dispositions = [{**entry, 'rule': rules[entry['clause_id']]} if entry['clause_id'] in rules else entry
                        for entry in dispositions]
        uow.connection.execute("UPDATE signoff_submission_state SET status='handled',dispositions_json=?,handled_at=?,lease_until=NULL WHERE submission_id=?",
                               (json.dumps(dispositions),now,submission['id']))
        # Receipt can arrive before handling. Until now acknowledged_at stayed NULL
        # so the ordinary inbox nudge backend could still discover unfinished work.
        uow.connection.execute('UPDATE inbox_deliveries SET acknowledged_at=? WHERE event_id=? '
            'AND acknowledged_at IS NULL AND outcome IS NOT NULL',(now,submission['processing']['event_id']))

    def apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx,submission = self.context(ctx,args,uow)
        state, now = submission['processing'], self.service.clock()
        identity = submission['id']
        if state['status']=='handled':
            raise DomainError('invalid_transition','Submission is already handled; check submission_id and do not resubmit')
        operation = plan.operation_name
        if operation=='signoffs_submission_claim':
            self.claim(ctx,submission,args['handler_version'],args.get('lease_seconds',300),uow)
        else:
            self.require_claim(ctx,submission,args['generation'],now)
            if operation=='signoffs_submission_resolve':
                clauses = args['clauses']
                if not clauses and not self.blank(submission):
                    raise DomainError('validation_error','clauses: supply every point; only a blank acknowledgment may omit all clauses')
                persisted = self.numbered(identity,clauses)
                if state['clauses'] is not None and state['clauses']!=persisted:
                    raise DomainError('idempotency_conflict','clauses: use signoffs_get with submission_id and repeat the '
                                      'same ordered kind and text values; do not copy clause IDs into resolve')
                uow.connection.execute('UPDATE signoff_submission_state SET clauses_json=? WHERE submission_id=?',
                                       (json.dumps(persisted),identity))
            elif operation=='signoffs_submission_block':
                uow.connection.execute("UPDATE signoff_submission_state SET status='blocked',blocker=?,lease_until=NULL WHERE submission_id=?",
                                       (args['reason'],identity))
            else:
                dispositions = args['dispositions']
                self.validate_dispositions(ctx, submission, dispositions, uow)
                self.finish(submission,dispositions,uow)
        return {'submission':self.view({'id':submission['signoff_id']},uow,identity)}
