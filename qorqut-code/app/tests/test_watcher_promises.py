"""``watcher_promises_list``: which promises are listed, decided by ``unmet`` and read through the engine.

Synthetic owner data and local operations only. Some states cannot be reached through the operations (a clause with no
disposition, a Task closed over an unsettled outcome); those rows are written directly.
"""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as NS
import unittest
from dataclasses import replace

from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import new_id, plain
from qorqut_operations.discussion.follows import ThreadItem
from qorqut_operations.discussion.threads import system_entry
from qorqut_operations.tasks.outcomes import record_verified

from qorqut.intake_contracts import WatcherPromises
from qorqut.watcher.operations import Watcher
from qorqut.watcher.promises import OWNER_OUTCOME, Outcome, Record, Target, Task, unmet

import test_signoff_task_followups as fixture


def record(**values):
    clause = {'source': ('signoff_submission', 's1'), 'clause': 'c1'}
    return Record(**{'at': '2026-11-01T00:00:00.000000Z', 'text': 'Send it', **clause, **values})


def outcome_row(**values):
    return record(source=None, clause=None, **values)


OPEN, DONE = Task('t', 'open'), Task('t', 'done')
CANCELLED, WAIVED = Task('t', 'cancelled'), Task('t', 'cancelled', True)
UNSETTLED = Outcome('o', 'open')


class UnmetTests(unittest.TestCase):
    def reasons(self, *records, **options):
        return [reason for reason, _ in unmet(records, **options)]

    def test_each_listed_reason(self):
        for expected, listed in (
                ('no_disposition', record()),
                ('closed_without_proof', record(disposition='tracked', task=CANCELLED)),
                ('closed_without_proof', record(disposition='tracked', task=DONE, outcome=UNSETTLED)),
                ('target_gone', record(disposition='waiting', target=Target('s', None))),
                ('target_gone', record(disposition='waiting', target=Target('s', 'cancelled'))),
                ('target_gone', record(disposition='waiting', target=Target('s', 'rejected'))),
                ('target_gone', record(disposition='waiting', target=Target('s', 'failed'))),
                ('target_gone', record(disposition='waiting', target=Target('s', 'conflicted'))),
                ('unsettled_on_closed_task', outcome_row(task=DONE, outcome=UNSETTLED))):
            with self.subTest(expected=expected, record=listed):
                self.assertEqual(self.reasons(listed), [expected])

    def test_each_never_listed_case(self):
        for case, silent in (
                ('done, with no proof rule connected', record(disposition='done')),
                ('satisfied', record(disposition='tracked', task=CANCELLED, outcome=Outcome('o', 'satisfied'))),
                ('waived', outcome_row(task=DONE, outcome=Outcome('o', 'waived'))),
                ('answered', record(disposition='answered')),
                ('no action', record(disposition='no_action')),
                ('open Task with an open outcome', record(disposition='tracked', task=OPEN, outcome=UNSETTLED)),
                ('done Task with no outcomes', record(disposition='tracked', task=DONE)),
                ('pending target', record(disposition='waiting', target=Target('s', 'pending'))),
                ('approved target', record(disposition='waiting', target=Target('s', 'approved'))),
                ('answered target', record(disposition='waiting', target=Target('s', 'answered'))),
                ('applied target', record(disposition='waiting', target=Target('s', 'applied'))),
                ('owner cancelled, clause', record(disposition='tracked', task=WAIVED, outcome=UNSETTLED)),
                ('owner cancelled, outcome', outcome_row(task=WAIVED, outcome=UNSETTLED))):
            with self.subTest(case=case):
                self.assertEqual(self.reasons(silent), [])

    def test_the_proof_rule_the_single_row_per_outcome_and_the_order(self):
        done = record(disposition='done')
        self.assertEqual(self.reasons(done, proof=lambda _: True), [])
        self.assertEqual(self.reasons(done, proof=lambda _: False), ['closed_without_proof'])
        clause = record(disposition='tracked', task=DONE, outcome=UNSETTLED)
        later = record(at='2026-11-02T00:00:00.000000Z', clause='c2')
        self.assertEqual([row for _, row in unmet([clause, outcome_row(task=DONE, outcome=UNSETTLED), later])],
                         [later, clause])


def now(**offset):
    return (datetime.now(timezone.utc) + timedelta(**offset)).isoformat(timespec='microseconds').replace('+00:00', 'Z')


LONG_AGO = '2026-01-01T00:00:00.000000Z'


class ReadTests(unittest.TestCase):
    agent = fixture.FollowupTests.agent
    coordinator = fixture.FollowupTests.coordinator
    post = fixture.FollowupTests.post
    posted = fixture.FollowupTests.posted
    respond = fixture.FollowupTests.respond
    inbox_result = fixture.FollowupTests.inbox_result
    item = fixture.FollowupTests.item
    stored = fixture.FollowupTests.stored
    submit = fixture.FollowupTests.submit
    read_submission = fixture.FollowupTests.read_submission
    handle_op = fixture.FollowupTests.handle_op
    ok = fixture.FollowupTests.ok
    intake = fixture.FollowupTests.intake
    track = fixture.FollowupTests.track

    def setUp(self):
        fixture.FollowupTests.setUp(self)
        self.watcher = self.agent('watcher')
        contexts = {ctx.principal_id: ctx for ctx in (self.ctx, self.worker, self.watcher)}
        self.policy.context_for = lambda principal_id, project_id=None, review_project_id=None, **_: replace(
            contexts[principal_id], project_id=project_id, review_project_id=review_project_id)
        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        self.app.registry = self.registry = registry
        Watcher(NS(application=self.app, registry=registry, signoffs=self.signoffs), runs=NS()).register()
        registry.freeze()
        self.signoff_number = 0

    # ----- fixtures ------------------------------------------------------------------------------------------------

    def start_run(self):
        with self.db.transaction() as uow:
            uow.repository('watcher_runs').insert({
                'id': new_id(), 'state': 'running', 'slot': now(), 'window_start': now(hours=-4), 'window_end': now(hours=4),
                'agent_id': self.watcher.principal_id, 'conversation_id': None, 'attempts': 1, 'queued_at': now(),
                'started_at': now(), 'seen_at': None, 'finished_at': None, 'result_json': None})

    def listed(self, ctx=None):
        answer = plain(self.ok_data(self.app.invoke(ctx or self.watcher, 'watcher_promises_list', {'scope': 'global'})))
        WatcherPromises.model_validate(answer)
        return answer

    def ok_data(self, result):
        self.assertEqual(result.status, 'ok', result.error)
        return result.data

    def call(self, ctx, operation, **args):
        return self.ok(self.app.invoke(ctx, operation, {'scope': 'global', **args}, {'idempotency_key': new_id()}))

    def request(self, *texts):
        self.signoff_number += 1
        signoff = self.posted(self.worker, key=f'intake-{self.signoff_number}')
        self.ok(self.submit(signoff, notes='; '.join(texts)))
        submission = self.read_submission(signoff)
        claimed = self.ok(self.handle_op('claim', signoff, submission, handler_version='promises-v1'))['submission']
        generation = claimed['processing']['generation']
        resolved = self.ok(self.handle_op('resolve', signoff, submission, generation=generation,
            clauses=[{'kind': 'request', 'text': text} for text in texts]))['submission']
        return signoff, resolved, generation

    def mark_handled(self, submission, *dispositions, at=None):
        rows = [{'clause_id': clause['id'], **disposition}
                for clause, disposition in zip(submission['processing']['clauses'], dispositions)]
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE signoff_submission_state SET status='handled',dispositions_json=?,handled_at=? "
                                   'WHERE submission_id=?', (json.dumps(rows), at or now(), submission['id']))

    def tracked(self, *texts):
        signoff, submission, generation = self.request(*texts)
        results = [self.ok(self.track(signoff, submission, generation, index)) for index in range(len(texts))]
        self.ok(self.handle_op('handle', signoff, submission, generation=generation,
                               dispositions=results[-1]['submission']['processing']['dispositions']))
        return submission, [result['task'] for result in results]

    def waive(self, task):
        outcome = task['outcomes'][0]
        self.call(self.ctx, 'tasks_outcome_decide', task_id=task['id'], outcome_id=outcome['id'],
                  expected_outcome_revision=outcome['revision'], decision='waive', reason='No longer wanted')

    def cancel_over_open_outcome(self, task_id):
        """A state the guards refuse today: a Task cancelled by an agent while its outcome is unsettled."""
        at = now()
        with self.db.transaction() as uow:
            uow.connection.execute('DROP TRIGGER tasks_required_outcomes_update')
            uow.connection.execute("UPDATE tasks SET status='cancelled',updated_at=? WHERE id=?", (at, task_id))
            system_entry(uow, ThreadItem(None, 'task', task_id), recorder_id=self.worker.principal_id, body='Cancelled.',
                         change={'from': 'open', 'to': 'cancelled'}, at=at)
        return at

    def plain_task(self, title):
        task = self.call(self.worker, 'tasks_create', title=title)['task']
        return task['id']

    # ----- through the engine --------------------------------------------------------------------------------------

    def test_a_promise_in_a_handled_input_with_no_record_is_listed(self):
        _, submission, _ = self.request('Send the signed lease ' * 20)
        self.mark_handled(submission)
        self.start_run()
        answer = self.listed()
        self.assertEqual((answer['total'], answer['more']), (1, False))
        item, = answer['items']
        self.assertEqual((item['reason'], item['clause'], item['source']['kind'], item['text_cut']),
                         ('no_disposition', 'c1', 'signoff_submission', True))
        self.assertEqual(item['text'], ('Send the signed lease ' * 20)[:200])
        self.assertNotIn('item_kind', item)

    def test_a_proven_completion_a_waiver_and_an_owner_cancellation_are_not_listed(self):
        _, (proven, waived) = self.tracked('Get screenshots', 'Verify billing')
        outcome = proven['outcomes'][0]
        with self.db.transaction() as uow:
            record_verified(uow, outcome_id=outcome['id'], expected_revision=outcome['revision'],
                evidence_key=outcome['evidence_key'], reference='read-back', recorded_by=self.worker.principal_id)
        self.call(self.worker, 'tasks_complete', task_id=proven['id'])
        self.waive(waived)
        self.call(self.worker, 'tasks_update', task_id=waived['id'], changes={'status': 'cancelled'})
        owners, agents = self.plain_task('Owner drops this'), self.plain_task('Agent drops this')
        for ctx, task_id in ((self.ctx, owners), (self.worker, agents)):
            self.call(ctx, 'tasks_update', task_id=task_id, changes={'status': 'cancelled'})
            _, submission, _ = self.request('Do ' + task_id)
            self.mark_handled(submission, {'kind': 'tracked', 'ref': {'type': 'task', 'id': task_id}})
        self.start_run()
        item, = self.listed()['items']
        self.assertEqual((item['reason'], item['task_id'], item['item_kind']), ('closed_without_proof', agents, 'track'))

    def test_a_cancellation_the_owner_approved_on_a_signoff_is_a_waiver(self):
        task_id = self.plain_task('Cancel with approval')
        self.policy.modes['tasks_update'] = 'signoff'
        held = self.app.invoke(self.worker, 'tasks_update', {'scope': 'global', 'task_id': task_id, 'changes': {'status': 'cancelled'}},
                               {'idempotency_key': new_id()})
        self.assertEqual(held.status, 'signoff_required', held.error)
        signoff = plain(held.signoff)
        approved = self.signoffs.review(self.ctx, signoff['id'], decision='approve',
            proposal_revision=signoff['proposal_revision'], payload_hash=signoff['payload_hash'],
            expected_status_revision=signoff['status_revision'], idempotency_key=new_id())
        self.assertNotEqual(approved.status, 'error', approved.error)
        self.signoffs.run_one(signoff['id'])
        self.policy.modes.clear()
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT status FROM tasks WHERE id=?', (task_id,)).fetchone()[0],
                             'cancelled')
        _, submission, _ = self.request('Do the approved thing')
        self.mark_handled(submission, {'kind': 'tracked', 'ref': {'type': 'task', 'id': task_id}})
        self.start_run()
        self.assertEqual(self.listed()['total'], 0)

    def test_a_waiting_clause_follows_the_signoff_that_replaced_its_target(self):
        first, second = (self.posted(self.worker, key=key) for key in ('first-target', 'second-target'))
        _, submission, _ = self.request('Wait for the answer')
        self.mark_handled(submission, {'kind': 'waiting', 'ref': {'type': 'signoff', 'id': first['id']}})
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE signoffs SET superseded_by_id=? WHERE id=?', (second['id'], first['id']))
        self.start_run()
        self.assertEqual(self.listed()['total'], 0)
        self.call(self.worker, 'signoffs_input_cancel', signoff_id=second['id'])
        item, = self.listed()['items']
        self.assertEqual((item['reason'], item['item_kind']), ('target_gone', 'dependency'))
        self.assertIn('signoff_id', item)

    def test_a_task_closed_inside_the_window_brings_in_an_older_input_once(self):
        submission, (task,) = self.tracked('Ship the report')
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE signoff_submission_state SET handled_at=? WHERE submission_id=?',
                                   (LONG_AGO, submission['id']))
        at = self.cancel_over_open_outcome(task['id'])
        self.start_run()
        for handled_at in (LONG_AGO, now()):
            with self.db.transaction() as uow:
                uow.connection.execute('UPDATE signoff_submission_state SET handled_at=? WHERE submission_id=?',
                                       (handled_at, submission['id']))
            item, = self.listed()['items']
            self.assertEqual((item['reason'], item['clause'], item['task_id'], item['at'], item['text']),
                             ('closed_without_proof', 'c1', task['id'], at, 'Ship the report'))

    def test_an_outcome_the_owner_added_shows_no_owner_text(self):
        task_id = self.plain_task('Owner requirement')
        self.call(self.ctx, 'tasks_outcome_add', task_id=task_id, outcome_key='owner', description='My private wording',
                  source_ref='owner', evidence_key='k', evidence_requirement='r',
                  next_actor_id=self.worker.principal_id, next_check_at='2099-01-01T00:00:00Z')
        self.cancel_over_open_outcome(task_id)
        self.start_run()
        answer = self.listed()
        item, = answer['items']
        self.assertEqual((item['reason'], item['text'], item['task_id']), ('unsettled_on_closed_task', OWNER_OUTCOME, task_id))
        self.assertIn('outcome_id', item)
        self.assertNotIn('private wording', json.dumps(answer))

    def test_an_input_the_watcher_may_not_read_is_not_exposed_or_counted(self):
        hidden, visible = self.request('Hidden request'), self.request('Visible request')
        self.mark_handled(hidden[1])
        self.mark_handled(visible[1])
        with self.db.transaction() as uow:
            uow.connection.execute('DROP TRIGGER signoffs_immutable_payload')
            uow.connection.execute("UPDATE signoffs SET review_scope_kind='project',review_project_id=? WHERE id=?",
                                   (self.project, hidden[0]['id']))
        self.start_run()
        self.assertEqual(self.listed()['total'], 2)
        self.watcher = replace(self.watcher, allowed_project_ids=frozenset())
        # ``self.worker`` is the fixture's configured coordinator, whose context the Watcher's Signoff reads ask for.
        contexts = {ctx.principal_id: ctx for ctx in (self.worker, self.watcher)}
        self.policy.context_for = lambda principal_id, project_id=None, review_project_id=None, **_: replace(
            contexts[principal_id], project_id=project_id, review_project_id=review_project_id)
        answer = self.listed()
        self.assertEqual((answer['total'], [item['text'] for item in answer['items']]), (1, ['Visible request']))

    def test_another_role_and_a_watcher_with_no_running_run_are_refused(self):
        result = self.app.invoke(self.watcher, 'watcher_promises_list', {'scope': 'global'})
        self.assertEqual((result.status, result.error['code']), ('error', 'invalid_transition'), result.error)
        self.assertIn('no running watch run', result.error['message'])
        self.start_run()
        for ctx in (self.worker, self.ctx):
            refused = self.app.invoke(replace(ctx, source='mcp') if ctx is self.ctx else ctx, 'watcher_promises_list',
                                      {'scope': 'global'})
            self.assertEqual((refused.status, refused.error['code']), ('error', 'forbidden'), refused.error)


if __name__ == '__main__':
    unittest.main()
