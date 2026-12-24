"""A clause waiting on something that ends is reopened, through the real Signoff, Task, outcome and inbox paths."""
import json
import unittest

from qorqut_operations.contracts import new_id, plain
from qorqut_operations.signoffs.dependencies import dependency_ended
from qorqut_operations.tasks.outcomes import record_verified
import test_signoff_submissions as submissions

QUESTION = {'title': 'Which copy?', 'kind': 'question', 'selection_mode': 'none', 'notes_required': True,
            'explanation': 'Which copy should be sent?'}
LATER = '2030-01-01T00:00:00.000000Z'


class DependencyEndedTests(unittest.TestCase):
    setUp = submissions.SubmissionTests.setUp
    agent = submissions.SubmissionTests.agent
    coordinator = submissions.SubmissionTests.coordinator
    post = submissions.SubmissionTests.post
    posted = submissions.SubmissionTests.posted
    respond = submissions.SubmissionTests.respond
    inbox_result = submissions.SubmissionTests.inbox_result
    item = submissions.SubmissionTests.item
    event_id = submissions.SubmissionTests.event_id
    submit = submissions.SubmissionTests.submit
    read_submission = submissions.SubmissionTests.read_submission
    handle_op = submissions.SubmissionTests.handle_op
    ok = submissions.SubmissionTests.ok
    claimed = submissions.SubmissionTests.claimed
    track = submissions.SubmissionTests.track
    records = submissions.SubmissionTests.records

    def waiting(self):
        """A handled submission whose two clauses wait on one follow-up question."""
        signoff, submission, generation = self.claimed()
        clauses = self.ok(self.handle_op('resolve', signoff, submission, generation=generation, clauses=[
            {'kind': 'request', 'text': 'Send the lease'},
            {'kind': 'informational', 'text': 'The keys are next door'}]))['submission']['processing']['clauses']
        target = self.posted(self.worker, key='which-copy', form=QUESTION)
        dispositions = [{'clause_id': clause['id'], 'kind': 'waiting', 'ref': {'type': 'signoff', 'id': target['id']}}
                        for clause in clauses]
        self.ok(self.handle_op('handle', signoff, submission, generation=generation, dispositions=dispositions))
        return signoff, submission, target, dispositions

    def store(self, submission, dispositions):
        """Write entries no tool writes yet: an ``outcome_id``, or a wait on a Task or an outcome."""
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE signoff_submission_state SET dispositions_json=? WHERE submission_id=?',
                                   (json.dumps(dispositions), submission['id']))

    def state(self, signoff, submission):
        return self.read_submission(signoff, submission['id'])['processing']

    def ended_events(self):
        with self.db.read() as uow:
            return [dict(row) for row in uow.connection.execute(
                "SELECT * FROM inbox_events WHERE event_type='dependency_ended' ORDER BY id")]

    def as_owner(self, name, args):
        return self.ok(self.app.invoke(self.ctx, name, {'scope': 'global', **args}, {'idempotency_key': new_id()}))

    def cancel(self, target):
        self.ok(self.app.invoke(self.worker, 'signoffs_input_cancel', {'scope': 'global', 'signoff_id': target['id']},
                                {'idempotency_key': new_id()}))

    def assert_reopened(self, entry, old):
        self.assertEqual((entry['clause_id'], entry['kind'], entry['was']), (old['clause_id'], 'reopened', old))
        self.assertTrue(entry['ended_at'])

    def test_cancelled_signoff_reopens_and_publishes_one_event(self):
        signoff, submission, target, dispositions = self.waiting()
        dispositions[1]['outcome_id'] = 'tracking-outcome'
        self.store(submission, dispositions)
        before, clauses = self.records(), self.state(signoff, submission)['clauses']
        self.cancel(target)
        state = self.state(signoff, submission)
        self.assertEqual((state['status'], state['generation'], state['handled_at'], state['claimed_by'],
                          state['lease_until'], state['blocker']), ('pending', 1, None, None, None, None))
        for entry, old in zip(state['dispositions'], dispositions):
            self.assert_reopened(entry, old)
        self.assertEqual((self.records(), state['clauses']), (before, clauses))
        [event] = self.ended_events()
        self.assertEqual((event['source_type'], event['source_id'], event['actor_id']), ('signoffs', signoff['id'], None))
        listed = self.item(signoff['id'], 'dependency_ended')
        self.assertEqual(self.event_id(listed), event['id'])
        self.assertEqual(self.item(signoff['id'])['submission_status'], 'pending')
        with self.db.transaction() as uow:
            self.assertEqual([row[0] for row in uow.connection.execute(
                'SELECT agent_id FROM inbox_deliveries WHERE event_id=?', (event['id'],))], [self.worker.principal_id])
            self.assertEqual(dependency_ended(uow, ref_type='signoff', ref_id=target['id'], good=False,
                                              actor_id=None), [])
        self.assertEqual(len(self.ended_events()), 1)

    def test_answered_signoff_reopens_only_the_untracked_entry(self):
        signoff, submission, target, dispositions = self.waiting()
        dispositions[1]['outcome_id'] = 'tracking-outcome'
        self.store(submission, dispositions)
        self.ok(self.submit(target, notes='The signed one.'))
        state = self.state(signoff, submission)
        self.assertEqual(state['status'], 'pending')
        self.assert_reopened(state['dispositions'][0], dispositions[0])
        self.assertEqual(state['dispositions'][1], dispositions[1])
        self.assertEqual(len(self.ended_events()), 1)

    def test_superseded_signoff_waits_for_its_successor(self):
        signoff, submission, generation = self.claimed()
        clause = self.ok(self.handle_op('resolve', signoff, submission, generation=generation,
            clauses=[{'kind': 'request', 'text': 'Rename the Task'}]))['submission']['processing']['clauses'][0]
        self.policy.modes['tasks_update'] = 'signoff'

        def propose(title, **options):
            result = self.app.invoke(self.worker, 'tasks_update',
                {'scope': 'global', 'task_id': 'work', 'changes': {'title': title}},
                {'idempotency_key': new_id(), **options})
            self.assertEqual(result.status, 'signoff_required', result.error)
            return plain(result.signoff)

        first = propose('First wording')
        dispositions = [{'clause_id': clause['id'], 'kind': 'waiting', 'ref': {'type': 'signoff', 'id': first['id']}}]
        self.ok(self.handle_op('handle', signoff, submission, generation=generation, dispositions=dispositions))
        successor = propose('Second wording', supersedes_signoff_id=first['id'],
                            expected_superseded_status_revision=first['status_revision'])
        state = self.state(signoff, submission)
        self.assertEqual((state['status'], state['dispositions'], self.ended_events()), ('handled', dispositions, []))
        with self.db.transaction() as uow:
            self.signoffs._update(self.signoffs._row(self.worker, successor['id'], uow), {'state': 'cancelled'}, uow)
        state = self.state(signoff, submission)
        self.assertEqual(state['status'], 'pending')
        self.assert_reopened(state['dispositions'][0], dispositions[0])
        self.assertEqual(len(self.ended_events()), 1)

    def test_cancelled_task_reopens_and_only_the_first_end_counts(self):
        signoff, submission, _, dispositions = self.waiting()
        waits = [{**entry, 'ref': {'type': 'task', 'id': 'work'}} for entry in dispositions]
        self.store(submission, waits)
        self.as_owner('tasks_complete', {'task_id': 'work', 'status': 'cancelled'})
        state = self.state(signoff, submission)
        self.assertEqual(state['status'], 'pending')
        for entry, old in zip(state['dispositions'], waits):
            self.assert_reopened(entry, old)
        self.assertEqual(len(self.ended_events()), 1)
        # A Task that ended well and is archived afterwards has not ended again.
        waits = [{**entry, 'ref': {'type': 'task', 'id': 'project-work'}, 'outcome_id': 'tracking-outcome'}
                 for entry in dispositions]
        self.store(submission, waits)
        for name, args in (('tasks_complete', {'status': 'done'}), ('tasks_update', {'changes': {'archived': True}})):
            self.ok(self.app.invoke(self.ctx.select_project(self.project), name,
                                    {'task_id': 'project-work', **args}, {'idempotency_key': new_id()}))
        self.assertEqual(self.state(signoff, submission)['dispositions'], waits)
        self.assertEqual(len(self.ended_events()), 1)

    def test_waived_and_verified_outcomes(self):
        signoff, submission, _, dispositions = self.waiting()
        outcomes = []
        for key in ('waived', 'verified'):
            task = self.as_owner('tasks_outcome_add', {'task_id': 'work', 'outcome_key': key, 'description': key,
                'source_ref': 'test:' + key, 'evidence_key': 'test:' + key, 'evidence_requirement': 'Verified result',
                'next_actor_id': self.worker.principal_id, 'next_check_at': LATER})['task']
            outcomes.append(next(item for item in task['outcomes'] if item['outcome_key'] == key))
        waits = [{**entry, 'ref': {'type': 'outcome', 'id': outcome['id']}}
                 for entry, outcome in zip(dispositions, outcomes)]
        waits[0]['outcome_id'] = outcomes[0]['id']
        self.store(submission, waits)
        self.as_owner('tasks_outcome_decide', {'task_id': 'work', 'outcome_id': outcomes[0]['id'],
            'expected_outcome_revision': outcomes[0]['revision'], 'decision': 'waive', 'reason': 'Not needed'})
        state = self.state(signoff, submission)
        self.assert_reopened(state['dispositions'][0], waits[0])
        self.assertEqual((state['status'], state['dispositions'][1], len(self.ended_events())), ('pending', waits[1], 1))
        with self.db.transaction() as uow:
            record_verified(uow, outcome_id=outcomes[1]['id'], expected_revision=outcomes[1]['revision'],
                evidence_key=outcomes[1]['evidence_key'], reference='provider-readback:receipt',
                recorded_by=self.worker.principal_id)
        self.assert_reopened(self.state(signoff, submission)['dispositions'][1], waits[1])
        self.assertEqual(len(self.ended_events()), 2)

    def test_reopened_clauses_are_claimed_tracked_and_handled_anew(self):
        signoff, submission, target, dispositions = self.waiting()
        self.cancel(target)
        clauses = self.state(signoff, submission)['clauses']
        generation = self.ok(self.handle_op('claim', signoff, submission,
                                            handler_version='v2'))['submission']['processing']['generation']
        # A new disposition is judged in full: the cancelled Signoff cannot be waited on again.
        refused = self.handle_op('handle', signoff, submission, generation=generation, dispositions=dispositions)
        self.assertEqual(refused.error['code'], 'validation_error', refused.error)
        tracked = self.track(signoff, submission, generation, clauses[0])
        handled = self.ok(self.handle_op('handle', signoff, submission, generation=generation, dispositions=[
            tracked, {'clause_id': clauses[1]['id'], 'kind': 'no_action', 'reason': 'Information only.'}]))['submission']
        self.assertEqual(handled['processing']['status'], 'handled')
        self.assertEqual(handled['processing']['dispositions'][0], tracked)


if __name__ == '__main__':
    unittest.main()
