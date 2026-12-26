"""Required results, separate from approval, a job's acceptance or a worker report.

Authenticated owner decisions settle items through ``tasks_outcome_decide``. The
agent that recorded an item may also settle it with a ``verified`` report naming
what it checked; another agent (a worker) can only report progress. A verified
item that proves wrong is reopened by that agent or Ordubashy with a ``reopened``
report naming the reason; one the owner settled is reopened by the owner alone.
``record_verified`` is a trusted host adapter port for provider readback.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

from qorqut_operations.application.plans import DATE, IDENTITY, PlanBuilder, apply_records, ref, require_revision, schema, timestamp
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.discussion.events import emit_event
from qorqut_operations.discussion.follows import ThreadItem
from qorqut_operations.discussion.threads import plan_comment
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.tasks import events
from qorqut_operations.tasks.models import is_date, normalize_snooze
from qorqut_operations.tasks.outcome_schema import PROJECT_UNRESOLVED_OUTCOMES, STALE_TASK_REOPEN
from qorqut_operations.tasks.scope import task_context, task_namespace
from qorqut_operations.tasks.snooze import recipients

NAMES = ('tasks_outcome_add', 'tasks_outcome_report', 'tasks_outcome_decide')
ENTRIES = tuple(CatalogEntry(name, False, 'records',
    frozenset({'dashboard', 'worker'}) if name == 'tasks_outcome_decide' else frozenset({'dashboard', 'worker', 'mcp'}),
    owner_only=name == 'tasks_outcome_decide') for name in NAMES)
SETTLED = ('satisfied', 'waived')
UNDELIVERED = 'Verification delivery blocked: no eligible responsible agent'
NAMED_OUTCOMES = 20
REOPENED = 'reopened'
TEXT = {'type': 'string', 'minLength': 1, 'maxLength': 2000}
WHEN = {'type': 'string', 'maxLength': 64}
REVISION = {'type': 'integer', 'minimum': 1}


def owner(ctx, uow):
    record = uow.repository('installation').get('service')
    principal = uow.repository('principals').get(ctx.principal_id)
    if (ctx.principal_kind != 'human' or not record or record['owner_principal_id'] != ctx.principal_id
            or not principal or not principal['active']):
        raise DomainError('forbidden', 'Only the authenticated installation owner can confirm, waive or reopen an outcome')


def item(uow, task_id, outcome_id):
    found = uow.repository('task_outcomes').get(outcome_id)
    if not found or found['task_id'] != task_id:
        raise DomainError('not_found', 'Acceptance item does not belong to this Task')
    return found


def read_items(uow, task_id):
    return [dict(row) for row in uow.connection.execute(
        'SELECT o.*, e.label AS evidence_label, e.reference AS evidence_reference, e.recorded_by AS evidence_recorded_by '
        'FROM task_outcomes o LEFT JOIN task_outcome_evidence e ON e.id=o.evidence_id WHERE o.task_id=? '
        'ORDER BY o.created_at,o.id', (task_id,))]


def open_outcomes(application, ctx, references, uow):
    """The unsettled outcomes on the named ``(project_id, task_id)`` Tasks. A Task the caller may not read is skipped."""
    from qorqut_operations.tasks import links
    operations, found = SimpleNamespace(application=application), []
    for project_id, task_id in dict.fromkeys(references):
        unsettled = [row for row in read_items(uow, task_id) if row['state'] not in SETTLED]
        if not unsettled:
            continue
        try:
            links.resolve(operations, ctx, {'project_id': project_id, 'task_id': task_id}, uow)
        except DomainError as error:
            if error.code not in links.HIDDEN:
                raise
            continue
        found.extend(unsettled)
    return found


def open_outcome_warnings(application, ctx, references, uow):
    """Result warnings for an operation that closed a record: nothing is refused or changed, the outcomes stay open."""
    found = open_outcomes(application, ctx, references, uow)
    warnings = [f"Outcome {row['id']} on Task {row['task_id']} is still open: {row['description'][:200]} "
                f"(next_check_at: {row['next_check_at'] or 'not set'})" for row in found[:NAMED_OUTCOMES]]
    if len(found) > NAMED_OUTCOMES:
        warnings.append(f'{len(found) - NAMED_OUTCOMES} more outcomes are still open and not named here.')
    return tuple(warnings)


def guard_plan(ctx, plan, uow):
    """Common prepared-record boundary: a cross-domain plan cannot mint proof.

    SQL guards below it protect Task closure even when an older host writes Task
    rows directly. This does not claim to sandbox trusted Python host code.
    """
    changes = [c for c in plan.changes if c.resource.resource_type in {'task_outcomes', 'task_outcome_evidence'}]
    if not changes:
        return
    if plan.operation_name not in NAMES:
        raise DomainError('forbidden', 'Acceptance records require their dedicated outcome operation')
    if plan.operation_name == 'tasks_outcome_decide':
        owner(ctx, uow)
    for change in changes:
        values = plain(change.values)
        if change.resource.resource_type == 'task_outcome_evidence':
            allowed = {'owner_confirmed', 'owner_waived', 'owner_reopened'} if plan.operation_name == 'tasks_outcome_decide' else {'worker_reported', 'unverified', 'verified'}
            if values.get('label') == 'verified' and plan.operation_name == 'tasks_outcome_report':
                found = uow.repository('task_outcomes').get(values.get('outcome_id'))
                if not found or found['created_by'] != ctx.principal_id:
                    raise DomainError('forbidden', 'Only the agent that recorded this outcome can mark it verified')
            if change.action != 'insert' or values.get('label') not in allowed or values.get('recorded_by') != ctx.principal_id:
                raise DomainError('forbidden', 'An agent report cannot mint verified or owner evidence')


def check_task_write(uow, change):
    """Helpful public refusal before the same invariant's SQL backstop.

    Called immediately before each row write, so earlier proof writes in the same
    transaction are visible. It covers generic and cross-domain prepared records.
    """
    if change.resource.resource_type == 'projects' and change.action == 'update':
        if change.values.get('archived_at') is not None and uow.connection.execute(
                PROJECT_UNRESOLVED_OUTCOMES.format(project_id='?'), (change.resource.resource_id,)).fetchone():
            raise DomainError('unresolved_outcomes', 'The project or a subproject still has required outcomes. Resolve them before archiving.')
        return
    if change.resource.resource_type != 'tasks' or change.action not in {'update', 'delete'}:
        return
    from qorqut_operations.tasks.types import attributes
    task = uow.repository('tasks', project_id=change.resource.project_id).get(change.resource.resource_id)
    if not task:
        return
    proposed = {**task, **plain(change.values)}
    structural = any(proposed.get(key) != task.get(key) for key in ('parent_id',)) or any(
        attributes(proposed)[key] != attributes(task)[key] for key in ('task_type', 'record_type'))
    hiding = (change.action == 'delete' or proposed['status'] in ('done', 'cancelled') or proposed.get('archived') or structural)
    if hiding:
        unresolved = uow.connection.execute(
            "WITH RECURSIVE descendants(id) AS (SELECT ? UNION SELECT t.id FROM tasks t JOIN descendants d ON t.parent_id=d.id) "
            "SELECT o.id FROM task_outcomes o JOIN descendants d ON o.task_id=d.id WHERE o.state NOT IN ('satisfied','waived') LIMIT 20",
            (task['id'],)).fetchall()
        if unresolved:
            raise DomainError('unresolved_outcomes', 'Required outcomes remain unresolved. Record matching proof or a linked owner waiver; keep the remaining work visible.',
                              details={'outcome_ids': [row[0] for row in unresolved]})
    if task['status'] in ('done', 'cancelled') and proposed['status'] not in ('done', 'cancelled'):
        if uow.connection.execute(STALE_TASK_REOPEN.format(task_id='?'), (task['id'],)).fetchone():
            raise DomainError('settled_outcomes', 'The required results of this Task are settled; a status change alone does not reopen '
                              'it. Reopen the wrong one: an agent with tasks_outcome_report label="reopened" and the reason in '
                              'reference (ids: tasks_get include_settled_outcomes=true), the owner on the Task. What the owner '
                              'settled, only they reopen.')


class OutcomeOperations:
    def __init__(self, tasks):
        self.tasks = tasks

    def descriptors(self):
        common = dict(scope_kinds=frozenset({'project', 'global'}), global_capability='read_global_context',
                      resolve_namespace=task_namespace, locate_scope=self.tasks.lookup, supports_signoff=False,
                      description='Track each required outcome independently. A worker report or job acceptance is not completion. '
                                  'The agent that recorded an outcome settles it with '
                                  'tasks_outcome_report label="verified" once it has checked the result itself; confirm/waive '
                                  'requires the authenticated owner.')
        followup = {'next_actor_id': IDENTITY, 'next_check_at': WHEN}
        properties = {
            NAMES[0]: ({'task_id': IDENTITY, 'outcome_key': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                       'description': TEXT, 'source_ref': TEXT, 'evidence_key': TEXT, 'evidence_requirement': TEXT,
                       'due': DATE, **followup},
                      ('task_id', 'outcome_key', 'description', 'source_ref', 'evidence_key', 'evidence_requirement', 'next_actor_id', 'next_check_at')),
            NAMES[1]: ({'task_id': IDENTITY, 'outcome_id': IDENTITY, 'expected_outcome_revision': REVISION,
                       'evidence_key': TEXT, 'reference': TEXT, 'label': {'enum': ['verified', 'worker_reported', 'unverified', REOPENED]},
                       'blocker': TEXT, **followup},
                      ('task_id', 'outcome_id', 'expected_outcome_revision', 'evidence_key', 'reference', 'label')),
            NAMES[2]: ({'task_id': IDENTITY, 'outcome_id': IDENTITY, 'expected_outcome_revision': REVISION,
                       'decision': {'enum': ['confirm', 'waive', 'reopen']}, 'reason': TEXT, **followup},
                      ('task_id', 'outcome_id', 'expected_outcome_revision', 'decision', 'reason')),
        }
        return tuple(OperationDescriptor(name, schema({'scope': {'enum': ['project', 'global']}, **fields}, required),
                    **{**common, 'description': common['description'] + (
                        ' Use outcome_key on retry.' if name == NAMES[0] else
                        ' Copy outcome_id from id, expected_outcome_revision from revision, and evidence_key from the Task outcomes[].'
                        ' A verified result that proves wrong: label="reopened" with the reason in reference opens it and its'
                        ' closed Task again; the Task keeps the reason.'
                        ' For every label but verified, provide next_actor_id and next_check_at.' if name == NAMES[1] else '')},
                    **({'owner_only': True, 'owner_session': True, 'exposure': frozenset({'dashboard', 'worker'})}
                               if name == 'tasks_outcome_decide' else {}),
                    prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow),
                    apply=self.apply, validate_targets=self.validate)
                     for name, (fields, required) in properties.items())

    def next_check(self, ctx, args, uow, builder):
        missing = [name for name in ('next_actor_id', 'next_check_at') if not args.get(name)]
        if missing:
            raise DomainError('validation_error', 'An unresolved outcome needs next_actor_id and next_check_at; '
                              'missing: ' + ', '.join(missing) + '. Supply the responsible actor and check time; '
                              'do not guess either.')
        self.tasks.assignee(ctx, args['next_actor_id'], uow, builder)
        return {'next_actor_id': args['next_actor_id'],
                'next_check_at': normalize_snooze(args['next_check_at'], builder.at),
                'check_attempts': 0, 'last_event_id': None}

    @staticmethod
    def require_reopenable(ctx, outcome, uow):
        if outcome['state'] not in SETTLED:
            raise DomainError('validation_error', 'Only a settled outcome needs reopening')
        if uow.repository('task_outcome_evidence').get(outcome['evidence_id'], required=True)['label'] != 'verified':
            raise DomainError('forbidden', 'The owner settled this outcome; only the owner reopens it, on the Task in the dashboard')
        if ctx.principal_id != outcome['created_by'] and not is_coordinator(uow.connection, ctx.principal_id):
            raise DomainError('forbidden', 'Only the agent that recorded this outcome, or Ordubashy, can reopen it; tell them the reason')

    def prepare(self, operation, ctx, args, options, uow):
        ctx = task_context(ctx, args, uow)
        task = self.tasks.require(ctx, uow, args['task_id'])
        builder = PlanBuilder(ctx, operation, args, 'Record required outcome', clock=self.tasks.clock,
                              namespace=task_namespace(ctx, args))
        builder.expect(ref('tasks', task['id'], ctx.project_id), task)
        if operation == NAMES[0]:
            identity = str(uuid5(NAMESPACE_URL, f'qorqut-outcome:{task["id"]}:{args["outcome_key"]}'))
            existing = uow.repository('task_outcomes').get(identity)
            definition = {key: args.get(key) for key in ('outcome_key', 'description', 'source_ref', 'evidence_key', 'evidence_requirement', 'due')}
            if existing:
                if any(existing[key] != value for key, value in definition.items()):
                    raise DomainError('idempotency_conflict', 'The stable outcome key already names a different requirement')
                builder.expect(ref('task_outcomes', identity, None), existing)
                return builder.build()
            if definition['due'] is not None and not is_date(definition['due']):
                raise DomainError('validation_error', 'Outcome due is a requested YYYY-MM-DD deadline')
            followup = self.next_check(ctx, args, uow, builder)
            builder.record('task_outcomes', identity, None, dict(id=identity, task_id=task['id'], **definition,
                           state='open', **followup, created_by=ctx.principal_id, created_at=builder.at, updated_at=builder.at), project_id=None)
            return builder.build()
        outcome = item(uow, task['id'], args['outcome_id'])
        require_revision(outcome, args['expected_outcome_revision'], argument='expected_outcome_revision')
        reopening = args.get('decision') == 'reopen' or args.get('label') == REOPENED
        if operation == NAMES[2]:
            owner(ctx, uow)
            decision = args['decision']
            if decision != 'reopen' and outcome['state'] in SETTLED:
                raise DomainError('revision_conflict', 'Outcome is already settled; stale input cannot change its disposition')
            if decision == 'reopen' and outcome['state'] not in SETTLED:
                raise DomainError('validation_error', 'Only a settled outcome needs reopening')
            label = {'confirm': 'owner_confirmed', 'waive': 'owner_waived', 'reopen': 'owner_reopened'}[decision]
            changes = dict(state={'confirm': 'satisfied', 'waive': 'waived', 'reopen': 'open'}[decision], blocker=None,
                           next_check_at=None)
            if decision == 'reopen':
                changes.update(self.next_check(ctx, args, uow, builder))
            reference = args['reason']
        else:
            if reopening:
                self.require_reopenable(ctx, outcome, uow)
            elif outcome['state'] in SETTLED:
                raise DomainError('revision_conflict', 'This outcome is settled and a report does not change it. If the result is wrong, '
                                  'reopen it with label="reopened" and the reason in reference', current_revision=outcome['revision'])
            if args['evidence_key'] != outcome['evidence_key']:
                raise DomainError('validation_error', 'evidence_key does not match this outcome. Read this Task with '
                                  'tasks_get and use the current evidence_key and evidence_requirement for that outcome; '
                                  'only report evidence that actually satisfies the requirement.')
            label, reference = args['label'], args['reference']
            if label == 'verified':
                if outcome['created_by'] != ctx.principal_id:
                    raise DomainError('forbidden', 'Only the agent that recorded this outcome can mark it verified; report it as worker_reported')
                changes = dict(state='satisfied', blocker=None, next_check_at=None)
            else:
                changes = dict(state='blocked' if args.get('blocker') else 'open', blocker=args.get('blocker'),
                               **self.next_check(ctx, args, uow, builder))
            if reopening:
                # The label says what holds now. The reason also stays in the Task's conversation, where the next report on
                # this outcome does not replace it.
                label, reference = 'unverified', 'Reopened: ' + reference
                plan_comment(ctx, uow, builder, ThreadItem(ctx.project_id, 'task', task['id']), note=reference, summary=None,
                             refs=(), relay=None, resolve=lambda refs: None, operation_name='tasks_comment', outcome=True)
        evidence_id = str(uuid4())
        builder.record('task_outcome_evidence', evidence_id, None, dict(id=evidence_id, outcome_id=outcome['id'],
                       outcome_revision=outcome['revision'], evidence_key=outcome['evidence_key'], label=label,
                       reference=reference, recorded_by=ctx.principal_id, created_at=builder.at), project_id=None)
        builder.record('task_outcomes', outcome['id'], outcome, {**changes, 'evidence_id': evidence_id, 'updated_at': builder.at}, project_id=None)
        if reopening:
            # Preserve the named item's accountable ancestry. These container writes
            # use the same revision-pinned plan; no raw data repair, unrelated outcome
            # transition, or sibling reopening is needed.
            container = task
            while container:
                if container['status'] in ('done', 'cancelled') or container['archived']:
                    builder.record('tasks', container['id'], container, {
                        'status': 'open' if container['status'] in ('done', 'cancelled') else container['status'],
                        'archived': False, 'updated_at': builder.at})
                else:
                    builder.expect(ref('tasks', container['id'], ctx.project_id), container)
                parent_id = container.get('parent_id')
                container = self.tasks.require(ctx, uow, parent_id) if parent_id else None
        return builder.build()

    def validate(self, ctx, plan, uow):
        guard_plan(ctx, plan, uow)

    def apply(self, ctx, plan, uow):
        ctx = task_context(ctx, plan.arguments, uow)
        guard_plan(ctx, plan, uow)
        task_id = plan.arguments['task_id']
        self.tasks.require(ctx, uow, task_id)
        comments = [plain(c.values) for c in plan.changes if c.resource.resource_type == 'thread_messages']
        written = [c.resource.resource_id for c in plan.changes if c.resource.resource_type == 'tasks' and c.action == 'update']
        before = {identity: events.state(uow, ctx.project_id, identity)
                  for identity in dict.fromkeys([*written, *([task_id] if comments else [])])}
        apply_records(ctx, plan, uow)
        notice = None
        if plan.operation_name == NAMES[2]:
            task = self.tasks.require(ctx, uow, task_id)
            outcome = item(uow, task_id, plan.arguments['outcome_id'])
            notice = dict(targets=outcome_targets(uow, self.tasks.ports.routing, task, outcome),
                          summary='Owner outcome decision: ' + plan.arguments['decision'] + '. Read the named Task outcome.',
                          marker={'outcome_decision': {'outcome_id': outcome['id'], 'evidence_id': outcome['evidence_id'],
                                                      'revision': outcome['revision'], 'decision': plan.arguments['decision']}})
            # No Task row usually changes. Tell the normal Task routes and responsible outcome actor
            # in this transaction; do not fake a Task revision change to manufacture a notification.
            if task_id not in before:
                events.announce(uow, self.tasks.ports.routing, ctx.project_id, task, ctx.principal_id, ['outcome_decided'],
                                responsibility=True, **notice)
        for identity, prior in before.items():
            # Refresh history/boards for each container, but only the named
            # Task gets an inbox event from this explicit decision.
            named = identity == task_id
            self.tasks.announce(ctx, uow, plan, prior, events.state(uow, ctx.project_id, identity), comments if named else [],
                                emit=named, outcome_notice=notice if named else None)
        return self.tasks.read('tasks_get', ctx, {'task_id': task_id}, uow)


def record_verified(uow, *, outcome_id, expected_revision, evidence_key, reference, recorded_by, now=None):
    """Trusted provider-readback adapter only; callers must verify the exact requirement.

    A send-accepted receipt cannot satisfy a read receipt or a stored schedule. No
    provider retry is performed here. Unknown effects must be reconciled upstream.
    """
    from qorqut_operations.signoffs.dependencies import note_write
    uow.require_write()
    found = uow.repository('task_outcomes').get(outcome_id, required=True)
    require_revision(found, expected_revision)
    if found['state'] in SETTLED or found['evidence_key'] != evidence_key or not str(reference).strip():
        raise DomainError('validation_error', 'Proof must match the unresolved exact outcome')
    at, identity = now or timestamp(), str(uuid4())
    uow.repository('task_outcome_evidence').insert(dict(id=identity, outcome_id=outcome_id,
        outcome_revision=expected_revision, evidence_key=evidence_key, label='verified', reference=reference,
        recorded_by=recorded_by, created_at=at))
    updated = uow.repository('task_outcomes').update(outcome_id, dict(state='satisfied', evidence_id=identity,
        next_check_at=None, blocker=None, updated_at=at), expected_revision=expected_revision)
    note_write(uow, 'outcome', outcome_id, found, updated)
    return updated


def outcome_targets(uow, routing, task, outcome):
    targets = set(recipients(uow, routing, task))
    actor = uow.repository('principals').get(outcome['next_actor_id'])
    if actor and actor['kind'] == 'agent':
        targets.add(actor['id'])
    elif actor:
        targets.update(routing.snooze_routes(uow, task['project_id'], task, [actor['id']]))
    return targets


def _reported(outcome):
    """The block somebody reported on this outcome, without what a failed delivery added behind it; None when nobody did."""
    if outcome['state'] != 'blocked':
        return None
    return (outcome['blocker'] or '').partition(UNDELIVERED)[0].removesuffix('; ') or None


def reconcile_outcomes(uow, routing, *, now=None, limit=500):
    """Durable checkpoint wakes on the existing Task inbox, not provider retries.

    One delivered wake per check time: the agent then records proof or a new check
    time. Without that the item waits, with a visible note, and is not re-sent.
    No eligible delivery is never treated as publication; those retry with back-off
    up to five times. A restart re-reads the persisted next_check_at.
    """
    uow.require_write()
    if type(limit) is not int or not 1 <= limit <= 5000:
        raise DomainError('validation_error', 'Outcome check batch size is between 1 and 5000')
    at = now or timestamp()
    due = uow.connection.execute('SELECT * FROM task_outcomes WHERE state NOT IN (\'satisfied\',\'waived\') '
        'AND next_check_at<=? ORDER BY next_check_at,id LIMIT ?', (at, limit)).fetchall()
    result = []
    for row in due:
        outcome = dict(row)
        task_row = uow.connection.execute('SELECT * FROM tasks WHERE id=?', (outcome['task_id'],)).fetchone()
        if not task_row:
            continue
        task = dict(task_row)
        targets = outcome_targets(uow, routing, task, outcome)
        event_id = emit_event(uow, project_id=task['project_id'], source_type=events.SOURCE_TYPE, source_id=task['id'],
            source_revision=task['revision'], actor_id=None, event_type='outcome_verification_due',
            summary='Required outcome needs verification: ' + outcome['description'], required=targets)
        attempt = min(outcome['check_attempts'] + 1, 5)
        exhausted = attempt >= 5
        reported = _reported(outcome)
        if event_id is not None:
            # Delivered: wake once. The agent answers with proof or a new check time.
            next_check, exhausted = None, False
            if UNDELIVERED in (outcome['blocker'] or ''):
                outcome.update(state='blocked' if reported else 'open', blocker=reported)
            blocker = outcome['blocker'] or 'Check time passed: record proof or set a new check time'
        else:
            next_check = None if exhausted else timestamp(lambda: datetime.fromisoformat(at.replace('Z', '+00:00')) + timedelta(minutes=5 * 2 ** (attempt - 1)))
            blocker = '; '.join([*([reported] if reported else []), UNDELIVERED, *(['retry limit reached'] if exhausted else [])])
        # A reminder reports nothing, so it leaves the revision alone: a report or an owner decision made from the earlier
        # reading still counts. The row was read in this same writing transaction.
        uow.connection.execute('UPDATE task_outcomes SET next_check_at=?,check_attempts=?,last_event_id=?,state=?,blocker=?,'
            'updated_at=? WHERE id=?', (next_check, attempt, event_id,
            'blocked' if exhausted or event_id is None else outcome['state'], blocker, at, outcome['id']))
        result.append({'task_id': task['id'], 'outcome_id': outcome['id'], 'event_id': event_id, 'blocked': exhausted or event_id is None})
    return result
