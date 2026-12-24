"""Ordubashy intake -> actual linked Tasks through the real Application API.

Synthetic owner data and installed local operations only; no provider calls.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3
from unittest.mock import patch
import unittest

from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.storage.database import Database
import test_signoff_submissions as fixture


class FollowupTests(unittest.TestCase):
    agent = fixture.SubmissionTests.agent
    coordinator = fixture.SubmissionTests.coordinator
    post = fixture.SubmissionTests.post
    posted = fixture.SubmissionTests.posted
    respond = fixture.SubmissionTests.respond
    inbox_result = fixture.SubmissionTests.inbox_result
    item = fixture.SubmissionTests.item
    stored = fixture.SubmissionTests.stored
    submit = fixture.SubmissionTests.submit
    read_submission = fixture.SubmissionTests.read_submission
    handle_op = fixture.SubmissionTests.handle_op
    ok = fixture.SubmissionTests.ok

    def setUp(self):
        fixture.SubmissionTests.setUp(self)
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'", (self.worker.principal_id,))

    def intake(self, *requests):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff, notes='; '.join(requests)))
        submission = self.read_submission(signoff)
        claimed = self.ok(self.handle_op('claim', signoff, submission, handler_version='followup-v1'))['submission']
        generation = claimed['processing']['generation']
        resolved = self.ok(self.handle_op('resolve', signoff, submission, generation=generation,
            clauses=[{'kind': 'request', 'text': text} for text in requests]))['submission']
        return signoff, resolved, generation

    def track(self, signoff, submission, generation, index=0, **extra):
        clause = submission['processing']['clauses'][index]
        args = {'generation': generation, 'clause_id': clause['id'], 'title': clause['text'],
                'evidence_key': 'exact-artifact:' + clause['id'], 'evidence_requirement': 'Read back the requested stored artifact',
                'next_check_at': '2099-01-01T00:00:00Z', **extra}
        return self.handle_op('track', signoff, submission, **args)

    def count(self, name):
        with self.db.read() as uow:
            return uow.connection.execute('SELECT count(*) FROM ' + name).fetchone()[0]

    def test_compound_request_creates_two_tasks_and_dispositions_once(self):
        signoff, submission, generation = self.intake('Get product screenshots', 'Verify billing switch')
        before = self.count('tasks')
        first = self.ok(self.track(signoff, submission, generation))
        second = self.ok(self.track(signoff, submission, generation, 1))
        self.assertNotEqual(first['task']['id'], second['task']['id'])
        self.assertEqual(self.count('tasks'), before + 2)
        self.assertEqual(self.count('task_outcomes'), 2)
        self.assertEqual(self.count('signoff_submission_tasks'), 2)
        for result in (first, second):
            self.assertEqual(result['task']['status'], 'open')
            outcome = result['task']['outcomes'][0]
            self.assertEqual((outcome['state'], outcome['evidence_id']), ('open', None))
            self.assertIn(submission['id'], outcome['source_ref'])
            self.assertEqual(outcome['next_actor_id'], self.worker.principal_id)
        dispositions = second['submission']['processing']['dispositions']
        self.assertEqual(len(dispositions), 2)
        self.ok(self.handle_op('handle', signoff, submission, generation=generation, dispositions=dispositions))
        replay = self.ok(self.track(signoff, submission, generation))
        self.assertEqual(replay['followup'], first['followup'])
        self.assertEqual(self.count('tasks'), before + 2)

    def test_downstream_task_commit_failure_rolls_back_all_local_records(self):
        signoff, submission, generation = self.intake('Get screenshots')
        before = self.count('tasks')
        actual = self.signoffs.submission_tasks.local_effect
        def fail(ctx, name, args, uow):
            result = actual(ctx, name, args, uow)
            if name == 'tasks_create':
                raise DomainError('injected_failure', 'Crash after Task write before acceptance/disposition')
            return result
        with patch.object(self.signoffs.submission_tasks, 'local_effect', side_effect=fail):
            result = self.track(signoff, submission, generation)
        self.assertEqual(result.error['code'], 'injected_failure')
        self.assertEqual(self.count('tasks'), before)
        self.assertEqual(self.count('task_outcomes'), 0)
        self.assertEqual(self.count('signoff_submission_tasks'), 0)
        self.ok(self.track(signoff, submission, generation))
        self.assertEqual(self.count('tasks'), before + 1)

    def test_outcome_commit_failure_also_rolls_back_task_and_source(self):
        signoff, submission, generation = self.intake('Check billing')
        before = self.count('tasks')
        actual = self.signoffs.submission_tasks.local_effect
        def fail(ctx, name, args, uow):
            result = actual(ctx, name, args, uow)
            if name == 'tasks_outcome_add':
                raise DomainError('injected_failure', 'Crash after outcome write before source binding')
            return result
        with patch.object(self.signoffs.submission_tasks, 'local_effect', side_effect=fail):
            result = self.track(signoff, submission, generation)
        self.assertEqual(result.error['code'], 'injected_failure')
        self.assertEqual(self.count('tasks'), before)
        self.assertEqual(self.count('task_outcomes'), 0)
        self.assertEqual(self.count('signoff_submission_tasks'), 0)

    def test_restart_after_commit_reuses_original_task_and_outcome(self):
        signoff, submission, generation = self.intake('Get screenshots')
        first = self.ok(self.track(signoff, submission, generation))
        self.db.close()
        self.db = Database(self.root / 'state.sqlite', assembly=self.db.assembly).open_existing()
        self.addCleanup(self.db.close)
        self.app.database = self.signoffs.database = self.db
        retry = self.ok(self.track(signoff, submission, generation))
        self.assertEqual(retry['followup'], first['followup'])
        self.assertEqual(self.count('task_outcomes'), 1)

    def test_concurrent_fresh_transport_keys_create_only_one_logical_followup(self):
        signoff, submission, generation = self.intake('One durable screenshot')
        before = self.count('tasks')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.track(signoff, submission, generation), range(2)))
        links = [self.ok(result)['followup'] for result in results]
        self.assertEqual(links[0], links[1])
        self.assertEqual(self.count('tasks'), before + 1)

    def test_changed_definition_and_arbitrary_handled_task_ref_are_rejected(self):
        signoff, submission, generation = self.intake('Get screenshots')
        clause = submission['processing']['clauses'][0]
        forged = self.handle_op('handle', signoff, submission, generation=generation,
            dispositions=[{'clause_id': clause['id'], 'kind': 'tracked', 'ref': {'type': 'task', 'id': 'work'}}])
        self.assertEqual(forged.error['code'], 'submission_unresolved')
        self.ok(self.track(signoff, submission, generation))
        changed = self.track(signoff, submission, generation, title='Publish screenshots instead')
        self.assertEqual(changed.error['code'], 'idempotency_conflict')
        self.assertEqual(self.count('task_outcomes'), 1)

    def test_takeover_fences_stale_handler_before_task_creation(self):
        self.signoffs.clock = lambda: '2030-01-01T00:00:00.000000Z'
        signoff, submission, generation = self.intake('Get screenshots')
        self.signoffs.clock = lambda: '2030-01-01T00:10:00.000000Z'
        next_claim = self.ok(self.handle_op('claim', signoff, submission, handler_version='v2'))['submission']
        before = self.count('tasks')
        denied = self.track(signoff, submission, generation)
        self.assertEqual(denied.error['code'], 'stale_submission_claim')
        self.assertEqual(self.count('tasks'), before)
        self.ok(self.track(signoff, submission, next_claim['processing']['generation']))
        self.assertEqual(self.count('tasks'), before + 1)

    def test_task_policy_cannot_be_bypassed_by_intake(self):
        signoff, submission, generation = self.intake('Get screenshots')
        before = self.count('tasks')
        for operation in ('tasks_create', 'tasks_outcome_add'):
            for mode in ('deny', 'signoff'):
                with self.subTest(operation=operation, mode=mode):
                    self.policy.modes[operation] = mode
                    result = self.track(signoff, submission, generation)
                    self.assertEqual(result.status, 'error')
                    self.assertEqual(self.count('tasks'), before)
                    self.assertEqual(self.count('task_outcomes'), 0)
                self.policy.modes.clear()

    def test_existing_task_link_enrolls_outcome_without_recreating_task(self):
        signoff, submission, generation = self.intake('Verify existing work')
        before = self.count('tasks')
        result = self.ok(self.track(signoff, submission, generation, task_id='work'))
        self.assertEqual(result['task']['id'], 'work')
        self.assertEqual(self.count('tasks'), before)
        with self.assertRaises((sqlite3.IntegrityError, DomainError)), self.db.transaction() as uow:
            uow.connection.execute("UPDATE signoff_submission_tasks SET task_id='project-work'")

    def test_former_coordinator_cannot_turn_intake_into_work(self):
        signoff, submission, generation = self.intake('Get screenshots')
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL WHERE id='service'")
        before = self.count('tasks')
        denied = self.track(signoff, submission, generation)
        self.assertEqual(denied.error['code'], 'forbidden')
        self.assertEqual(self.count('tasks'), before)

    def test_wrong_clause_and_cross_scope_task_cannot_be_bound(self):
        signoff, submission, generation = self.intake('Get screenshots')
        before = self.count('tasks')
        wrong = self.track(signoff, submission, generation, clause_id='another-submission:0')
        self.assertEqual(wrong.error['code'], 'validation_error')
        cross_scope = self.track(signoff, submission, generation, task_id='project-work')
        self.assertEqual(cross_scope.error['code'], 'not_found')
        self.assertEqual(self.count('tasks'), before)
        self.assertEqual(self.count('signoff_submission_tasks'), 0)

    def test_settled_followup_replay_cannot_reopen_or_duplicate_work(self):
        signoff, submission, generation = self.intake('Get screenshots')
        first = self.ok(self.track(signoff, submission, generation))
        task, outcome = first['task'], first['task']['outcomes'][0]
        self.ok(self.app.invoke(self.ctx, 'tasks_outcome_decide', {'scope': 'global', 'task_id': task['id'],
            'outcome_id': outcome['id'], 'expected_outcome_revision': outcome['revision'], 'decision': 'waive',
            'reason': 'Owner no longer needs screenshots'}, {'idempotency_key': new_id()}))
        self.ok(self.app.invoke(self.worker, 'tasks_complete', {'scope': 'global', 'task_id': task['id']},
                                {'idempotency_key': new_id()}))
        replay = self.ok(self.track(signoff, submission, generation))
        self.assertEqual(replay['task']['status'], 'done')
        self.assertEqual(replay['task']['outcomes'][0]['state'], 'waived')
        self.assertEqual(self.count('task_outcomes'), 1)


if __name__ == '__main__':
    unittest.main()
