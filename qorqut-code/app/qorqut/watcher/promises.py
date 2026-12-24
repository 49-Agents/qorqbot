"""``watcher_promises_list``: the individual promises that went wrong, worked out by the server.

``unmet`` alone decides what is listed. It takes neutral ``Record`` values and reads nothing, so another source of promises
only has to build records. ``Promises`` reads the Signoff intake and the Tasks into them: the inputs handled inside the
run's window and the Tasks closed inside it, each only through the Watcher's own authorized reads. Nothing is stored.

No text of the owner leaves this read: a clause shows the agent's label, an outcome its description, and an outcome a
person wrote the fixed ``OWNER_OUTCOME``.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
import json

from qorqut_operations.contracts import ChangeSet, DomainError, plain
from qorqut_operations.records.public_ids import is_public
from qorqut_operations.signoffs.task_followups import SubmissionTaskFollowups
from qorqut_operations.tasks.outcomes import SETTLED, read_items
from qorqut_operations.tasks.schema import CLOSED_STATES

from qorqut.composition.public_ids import names
from qorqut.native_chat.fresh_runs import moment, stamp

LIMIT = 50
TEXT_MAX = 200
OWNER_OUTCOME = 'Outcome added by the owner'
# The item kind each disposition records (see ``qorqut/intake_contracts.py``).
ITEM_KIND = {'done': 'result', 'answered': 'answer', 'tracked': 'track', 'waiting': 'dependency', 'blocked': 'blocker',
             'no_action': 'information'}
GONE_STATES = ('cancelled', 'rejected', 'failed', 'conflicted')
# How long after a Task's thread entry its Signoff is marked applied: both are written in one transaction.
APPLY_GAP = timedelta(seconds=10)


@dataclass(frozen=True)
class Task:
    id: str
    status: str
    waived: bool = False          # cancelled by the owner, or with the owner's approval


@dataclass(frozen=True)
class Outcome:
    id: str
    state: str


@dataclass(frozen=True)
class Target:
    """The Signoff a waiting clause names. ``state`` is that of the last Signoff that replaced it, None when there is none."""
    id: str
    state: str | None


@dataclass(frozen=True)
class Record:
    """One promise. A clause has ``source`` (kind, id) and ``clause``; a Task's outcome on its own has neither."""
    at: str
    text: str
    source: tuple[str, str] | None = None
    clause: str | None = None
    disposition: str | None = None
    task: Task | None = None
    outcome: Outcome | None = None
    target: Target | None = None


def target_gone(target: Target) -> bool:
    """Whether nothing is left to wait for."""
    return target.state is None or target.state in GONE_STATES


def _reason(record: Record, proof) -> str | None:
    task, outcome = record.task, record.outcome
    if outcome and outcome.state in SETTLED:
        return None
    if task and task.status == 'cancelled' and task.waived:
        return None
    closed = bool(task) and task.status in CLOSED_STATES
    if record.clause is None:
        return 'unsettled_on_closed_task' if closed and outcome else None
    if record.disposition is None:
        return 'no_disposition'
    if record.disposition in ('answered', 'no_action'):     # a stored answer was checked against its reply when written
        return None
    if record.disposition == 'done':                        # with no proof rule the server does not know, so says nothing
        return 'closed_without_proof' if proof and not proof(record) else None
    if record.disposition == 'tracked':
        return 'closed_without_proof' if task and (task.status == 'cancelled' or closed and outcome) else None
    if record.disposition == 'waiting':
        return 'target_gone' if record.target and target_gone(record.target) else None
    return None


def unmet(records, proof: Callable[[Record], bool] | None = None) -> list[tuple[str, Record]]:
    """``(reason, record)`` for every promise that went wrong, newest first. ``proof`` says whether a ``done`` record is
    proven; with none connected no ``done`` record is listed. An outcome a clause row already covers is not repeated."""
    found = [(reason, record) for record in records if (reason := _reason(record, proof))]
    covered = {record.outcome.id for _, record in found if record.clause and record.outcome}
    found = [(reason, record) for reason, record in found if record.clause or record.outcome.id not in covered]
    return sorted(found, key=lambda pair: pair[1].at, reverse=True)


class Promises:
    def __init__(self, runtime, *, proof=None):
        self.runtime, self.app, self.proof = runtime, runtime.application, proof

    def read(self, ctx, window, uow) -> dict:
        records = self.records(ctx, window['start'], window['end'], uow)
        found = unmet(records, self.proof)
        return {'window': window, 'items': self.items(found[:LIMIT], uow), 'total': len(found), 'more': len(found) > LIMIT}

    # ----- access ------------------------------------------------------------------------------------------------------

    def allowed(self, ctx, project_id, operation, uow):
        """``ctx`` selected on the record's own scope when ``operation`` is allowed there, else None."""
        try:
            scoped = self.app.current_context(replace(ctx, project_id=project_id, review_project_id=project_id), uow)
            decision = self.app.authorize(scoped, self.app.registry.get(operation), (), uow,
                                          namespace='project:' + project_id if project_id else 'global')
        except DomainError:
            return None
        return scoped if decision.mode == 'allow' else None

    def readable_signoff(self, ctx, signoff_id, project_id, uow) -> bool:
        scoped = self.allowed(ctx, project_id, 'signoffs_get', uow)
        if scoped is None:
            return False
        try:
            self.runtime.signoffs._row(self.runtime.signoffs._context(scoped, uow), signoff_id, uow)
        except DomainError:
            return False
        return True

    # ----- the records -------------------------------------------------------------------------------------------------

    def records(self, ctx, start, end, uow) -> list[Record]:
        tasks = {}                      # id -> (Task, closed_at) or None when the Watcher may not read it

        def task(identity):
            if identity not in tasks:
                tasks[identity] = self.task(ctx, identity, uow)
            return tasks[identity]

        def closed_inside(identity):
            found = task(identity)
            return bool(found and found[1] and start <= found[1] <= end)

        closed = [row['id'] for row in uow.connection.execute(
            "SELECT t.id FROM tasks t WHERE t.status IN ('done','cancelled') AND t.updated_at>=? "
            'AND EXISTS (SELECT 1 FROM task_outcomes o WHERE o.task_id=t.id) ORDER BY t.id', (start,))]
        closed = [identity for identity in closed if closed_inside(identity)]

        handled = "SELECT submission_id FROM signoff_submission_state WHERE status='handled' AND handled_at>=? AND handled_at<=?"
        inside = {row[0] for row in uow.connection.execute(handled, (start, end))}
        # A Task closed inside the window brings in every clause tracked on it, whenever its input was handled.
        tracked_on_closed = {row[0] for identity in closed for row in uow.connection.execute(
            'SELECT submission_id FROM signoff_submission_tasks WHERE task_id=?', (identity,))}

        records = []
        for submission_id in sorted(inside | tracked_on_closed):
            row = uow.connection.execute(
                'SELECT s.signoff_id,g.review_project_id,p.status,p.handled_at,p.clauses_json,p.dispositions_json '
                'FROM signoff_submissions s JOIN signoff_submission_state p ON p.submission_id=s.id '
                'JOIN signoffs g ON g.id=s.signoff_id WHERE s.id=?', (submission_id,)).fetchone()
            if row['status'] != 'handled' or not self.readable_signoff(ctx, row['signoff_id'], row['review_project_id'], uow):
                continue
            dispositions = {item['clause_id']: item for item in json.loads(row['dispositions_json'] or '[]')}
            for position, clause in enumerate(json.loads(row['clauses_json'] or '[]'), 1):
                record = self.clause(ctx, clause, dispositions.get(clause['id']), submission_id, task, uow)
                if record is None:
                    continue
                at = row['handled_at']
                if record.task and closed_inside(record.task.id):
                    at = task(record.task.id)[1]
                elif submission_id not in inside:
                    continue
                records.append(replace(record, at=at, source=('signoff_submission', submission_id), clause=f'c{position}'))

        for identity in closed:
            found, closed_at = task(identity)
            for item in read_items(uow, identity):
                if item['state'] not in SETTLED:
                    records.append(Record(at=closed_at, text=self.description(item, uow), task=found,
                                          outcome=Outcome(item['id'], item['state'])))
        return records

    def clause(self, ctx, clause, disposition, submission_id, task, uow) -> Record | None:
        """One clause with what it points at, or None when that is something the Watcher may not read."""
        kind = disposition['kind'] if disposition else None
        reference = (disposition or {}).get('ref')
        binding = SubmissionTaskFollowups.binding(uow, submission_id, clause['id'])
        linked = outcome = target = None
        task_id = binding['task_id'] if binding else reference['id'] if kind in ('tracked', 'done') and reference \
            and reference['type'] == 'task' else None
        if task_id:
            found = task(task_id)
            if found is None:
                return None
            linked = found[0]
        if binding:
            stored = uow.repository('task_outcomes').get(binding['outcome_id'])
            outcome = stored and Outcome(stored['id'], stored['state'])
        if kind == 'waiting':
            target = self.target(ctx, reference['id'], uow)
            if target is None:
                return None
        return Record(at='', text=clause['text'], disposition=kind, task=linked, outcome=outcome, target=target)

    def task(self, ctx, identity, uow):
        """``(Task, closed_at)``, or None when the Watcher may not read it. ``closed_at`` is None while it is open."""
        row = uow.connection.execute('SELECT * FROM tasks WHERE id=?', (identity,)).fetchone()
        if row is None or self.allowed(ctx, row['project_id'], 'tasks_get', uow) is None:
            return None
        if row['status'] not in CLOSED_STATES:
            return Task(identity, row['status']), None
        entry = uow.connection.execute(
            "SELECT recorder_id,created_at,json_extract(change_json,'$.to') AS moved_to FROM thread_messages "
            "WHERE project_id IS ? AND item_type='task' AND item_id=? AND kind='system' "
            "AND json_extract(change_json,'$.to') IN ('done','cancelled') ORDER BY created_at DESC,rowid DESC LIMIT 1",
            (row['project_id'], identity)).fetchone()
        if entry and entry['moved_to'] != row['status']:
            entry = None
        if entry:
            closed_at = entry['created_at']
        else:
            closed_at = (row['status'] == 'done' and row['latest_completed_at']) or row['updated_at']
        waived = row['status'] == 'cancelled' and self.owner_waived(entry, identity, uow)
        return Task(identity, row['status'], waived), closed_at

    def owner_waived(self, entry, task_id, uow) -> bool:
        """Whether this cancellation counts as the owner's waiver: the installation owner made it, or approved the one
        applied Signoff it came from. When the records do not show that, it does not."""
        if entry is None:
            return False
        owner = uow.repository('installation').get('service')['owner_principal_id']
        if entry['recorder_id'] == owner:
            return True
        actor = uow.repository('principals').get(entry['recorder_id'])
        if not actor or actor['kind'] != 'agent':
            return False
        latest = stamp(moment(entry['created_at']) + APPLY_GAP)
        matches = []
        for row in uow.connection.execute(
                "SELECT payload_hash,change_set,decision_json FROM signoffs WHERE state='applied' AND applied_at>=? "
                "AND applied_at<=? AND proposer_principal_id=? AND EXISTS (SELECT 1 FROM json_each(expected_targets_json) t "
                "WHERE json_extract(t.value,'$.resource.resource_type')='tasks' "
                "AND json_extract(t.value,'$.resource.resource_id')=?)",
                (entry['created_at'], latest, entry['recorder_id'], task_id)):
            plan = ChangeSet.from_bytes(row['change_set'], expected_hash=row['payload_hash'])
            if any(change.kind == 'record' and change.resource.resource_type == 'tasks'
                   and change.resource.resource_id == task_id and plain(change.values).get('status') == 'cancelled'
                   for change in plan.changes):
                matches.append(json.loads(row['decision_json'] or '{}'))
        return len(matches) == 1 and matches[0].get('kind') == 'approve' and matches[0].get('by') == owner

    def target(self, ctx, signoff_id, uow) -> Target | None:
        """The waiting clause's Signoff, judged at the end of its chain of replacements; None when it may not be read."""
        query = 'SELECT review_project_id,state,superseded_by_id FROM signoffs WHERE id=?'
        row = uow.connection.execute(query, (signoff_id,)).fetchone()
        if row is None:
            return Target(signoff_id, None)
        if not self.readable_signoff(ctx, signoff_id, row['review_project_id'], uow):
            return None
        seen = {signoff_id}
        while row is not None and row['superseded_by_id']:
            following = row['superseded_by_id']
            if following in seen:           # a loop has no last Signoff
                return Target(signoff_id, None)
            seen.add(following)
            row = uow.connection.execute(query, (following,)).fetchone()
        return Target(signoff_id, row and row['state'])

    @staticmethod
    def description(item, uow) -> str:
        creator = uow.repository('principals').get(item['created_by'])
        return item['description'] if creator and creator['kind'] == 'agent' else OWNER_OUTCOME

    # ----- the answer --------------------------------------------------------------------------------------------------

    @staticmethod
    def items(found, uow) -> list[dict]:
        pairs = []
        for _, record in found:
            pairs += [('record', record.source and record.source[1]), ('task', record.task and record.task.id),
                      ('record', record.outcome and record.outcome.id), ('record', record.target and record.target.id)]
        public = names(uow, pairs)
        items = []
        for reason, record in found:
            item = {'reason': reason, 'text': record.text[:TEXT_MAX], 'at': record.at}
            if len(record.text) > TEXT_MAX:
                item['text_cut'] = True
            if record.clause:
                kind, identity = record.source
                item.update(source={'kind': kind, 'id': public.get(identity, identity)}, clause=record.clause)
                if record.disposition:
                    item['item_kind'] = ITEM_KIND[record.disposition]
            for key, value in (('task_id', record.task), ('outcome_id', record.outcome),
                               ('signoff_id', record.target if reason == 'target_gone' else None)):
                if value is not None:
                    name = public.get(value.id, value.id)
                    if is_public(name):
                        item[key] = name
            items.append(item)
        return items


__all__ = ['OWNER_OUTCOME', 'Outcome', 'Promises', 'Record', 'Target', 'Task', 'target_gone', 'unmet']
