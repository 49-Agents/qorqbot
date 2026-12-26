"""Ordubashy intake -> actual linked Tasks through the real Application API.

Synthetic owner data and installed local operations only; no provider calls.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3
from types import SimpleNamespace as NS
from unittest.mock import patch
import unittest

from qorqut.domains.tasks.relocation import HostRelocation
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.storage.database import Database
import test_inbox_resolve as resolver
import test_signoff_submissions as fixture
from test_signoff_submissions import STAMP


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

    def test_wrong_clause_cannot_be_bound(self):
        signoff, submission, generation = self.intake('Get screenshots')
        before = self.count('tasks')
        wrong = self.track(signoff, submission, generation, clause_id='another-submission:0')
        self.assertEqual(wrong.error['code'], 'validation_error')
        self.assertEqual(self.count('tasks'), before)
        self.assertEqual(self.count('signoff_submission_tasks'), 0)

    def reply(self, ctx, project, task_id):
        ctx = replace(ctx, project_id=project, review_project_id=project)
        self.ok(self.app.invoke(ctx, 'tasks_comment', {'scope': 'project' if project else 'global', 'task_id': task_id,
            'text': 'The venue is booked.', 'for_owner': True}, {'idempotency_key': new_id()}))
        with self.db.read() as uow:
            return uow.connection.execute('SELECT id FROM thread_messages WHERE project_id IS ? AND item_id=? '
                'AND recorder_id=?', (project, task_id, ctx.principal_id)).fetchone()[0]

    def second_project(self, *, authorized):
        project = new_id()
        with self.db.transaction() as uow:
            uow.repository('projects').insert({'id': project, 'name': 'Second project', 'slug': 'second',
                                               'workspace': 'second'})
            uow.repository('tasks', project_id=project).insert({'id': 'second-work', 'title': 'Other work',
                'status': 'working', 'created_by': self.owner})
        if authorized:
            self.worker = replace(self.worker, allowed_project_ids=self.worker.allowed_project_ids | {project})
        return project

    def stored_on(self, task_id):
        with self.db.read() as uow:
            rows = []
            for query in ('SELECT * FROM tasks WHERE id=?', 'SELECT * FROM task_outcomes WHERE task_id=?'):
                rows += [dict(row) for row in uow.connection.execute(query, (task_id,))]
            rows += [dict(row) for row in uow.connection.execute('SELECT * FROM inbox_changes')
                     if task_id in str(dict(row))]
        return str(rows)

    def test_global_input_tracks_and_handles_a_task_in_an_authorized_project(self):
        signoff, submission, generation = self.intake('Book the private venue')
        before = self.count('tasks')
        tracked = self.ok(self.track(signoff, submission, generation, task_id='project-work', title='Book a venue'))
        self.assertEqual(tracked['task']['id'], 'project-work')
        handled = self.ok(self.handle_op('handle', signoff, submission, generation=generation,
                                         dispositions=tracked['submission']['processing']['dispositions']))
        self.assertEqual(handled['submission']['processing']['status'], 'handled')
        replay = self.ok(self.track(signoff, submission, generation, task_id='project-work', title='Book a venue'))
        self.assertEqual(replay['followup'], tracked['followup'])
        self.assertEqual(self.count('tasks'), before)
        self.assertEqual(self.count('signoff_submission_tasks'), 1)
        self.assertEqual(self.count('task_outcomes'), 1)

        # A project worker reads the reference and never the owner's text.
        worker = replace(self.agent('session'), project_id=self.project, review_project_id=self.project,
                         global_capabilities=frozenset())
        read = self.app.invoke(worker, 'tasks_get', {'scope': 'project', 'task_id': 'project-work'})
        seen = str(self.ok(read))
        self.assertIn(f"signoff-submission:{submission['id']}#clause:", seen)
        self.assertNotIn('private venue', seen)
        self.assertNotIn('private venue', self.stored_on('project-work'))

    def project_card(self, *requests, about=True):
        """A card of the Example project, about its Task or not, answered by the owner and resolved into these requests."""
        def here(ctx):
            return replace(ctx, project_id=self.project, review_project_id=self.project)
        def call(name, args, ctx=None):
            return self.app.invoke(here(ctx or self.worker), name, {'scope': 'project', **args}, {'idempotency_key': new_id()})
        signoff = self.ok(call('signoffs_input_create', {'request_key': new_id(), 'form': self.form,
            **({'source': {'type': 'task', 'id': 'project-work', 'project_id': self.project}} if about else {})}))['signoff']
        self.ok(self.signoffs.respond(here(self.ctx), signoff['id'], proposal_revision=signoff['proposal_revision'],
            payload_hash=signoff['payload_hash'], expected_status_revision=signoff['status_revision'],
            idempotency_key=new_id(), notes='; '.join(requests)))
        identity = self.ok(call('signoffs_get', {'signoff_id': signoff['id']}))['signoff']['decision']['submission_id']
        def step(name, **args):
            return call('signoffs_submission_' + name, {'signoff_id': signoff['id'], 'submission_id': identity, **args})
        generation = self.ok(step('claim', handler_version='followup-v1'))['submission']['processing']['generation']
        clauses = self.ok(step('resolve', generation=generation,
            clauses=[{'kind': 'request', 'text': text} for text in requests]))['submission']['processing']['clauses']
        def track(index, task_id):
            return step('track', generation=generation, clause_id=clauses[index]['id'], title=clauses[index]['text'],
                task_id=task_id, evidence_key='exact-artifact:' + clauses[index]['id'],
                evidence_requirement='Read back the stored artifact', next_check_at='2099-01-01T00:00:00Z')
        return NS(step=step, track=track, generation=generation)

    def move(self, task_id, source, destination):
        self.tasks.relocation.adapters = (HostRelocation(self.app),)
        ctx = replace(self.ctx, project_id=source)
        with self.db.transaction() as uow:
            inspection = self.tasks.relocation.inspect(ctx, uow, source, destination, [task_id])
            self.assertEqual(inspection.blockers, [])
            self.tasks.relocation.apply(ctx, uow, source, destination, [task_id], inspection.fingerprint(self.owner),
                                        move_id=new_id(), at=STAMP)
        return inspection

    def test_an_old_card_is_followed_up_on_its_task_after_the_task_moved(self):
        card = self.project_card('Book the venue', 'Send the invoice')
        other = self.project_card('Book the venue', about=False)
        first = self.ok(card.track(0, 'project-work'))
        second = self.second_project(authorized=True)
        counts = self.move('project-work', self.project, second).counts
        self.assertEqual((counts['promised_results'], counts['card_follow_ups'], counts['input_links']), (1, 1, 1))

        self.assertEqual(self.ok(card.track(0, 'project-work'))['followup'], first['followup'])
        # Not yet recorded, but the card is about this Task and it has left the card's project.
        later = self.ok(card.track(1, 'project-work'))
        dispositions = later['submission']['processing']['dispositions']
        handled = self.ok(card.step('handle', generation=card.generation, dispositions=dispositions))
        self.assertEqual(handled['submission']['processing']['status'], 'handled')
        self.assertEqual(self.count('task_outcomes'), 2)

        # A new link stays as restricted as before: another card, or another Task of that project.
        self.assertEqual(other.track(0, 'project-work').error['code'], 'forbidden')
        self.assertEqual(other.track(0, 'second-work').error['code'], 'forbidden')

        # Losing access to the Task's new project stops the old card too.
        self.worker = replace(self.worker, allowed_project_ids=self.worker.allowed_project_ids - {second})
        self.assertEqual(card.track(0, 'project-work').error['code'], 'not_found')

    def test_global_input_cannot_reach_a_project_ordubashy_is_not_authorized_in(self):
        self.second_project(authorized=False)
        signoff, submission, generation = self.intake('Get screenshots')
        refused = self.track(signoff, submission, generation, task_id='second-work')
        self.assertEqual(refused.error['code'], 'not_found')
        self.assertIn('where Ordubashy is authorized', refused.error['message'])
        self.assertNotIn('Second project', str(refused.error))
        self.assertEqual(self.count('task_outcomes'), 0)
        self.assertEqual(self.count('signoff_submission_tasks'), 0)

    def test_denied_write_in_the_task_project_names_the_project_and_rule(self):
        signoff, submission, generation = self.intake('Get screenshots')
        self.policy.modes['tasks_outcome_add'] = 'deny'
        refused = self.track(signoff, submission, generation, task_id='project-work')
        self.assertEqual(refused.error['code'], 'policy_denied')
        self.assertIn('Example project', refused.error['message'])
        self.assertIn('where Ordubashy is authorized', refused.error['message'])
        self.assertEqual(self.count('signoff_submission_tasks'), 0)

    def test_project_input_links_to_global_and_never_to_another_project(self):
        self.second_project(authorized=True)
        here = replace(self.worker, project_id=self.project, review_project_id=self.project)
        scope = {'scope': 'project'}
        signoff = self.ok(self.app.invoke(here, 'signoffs_input_create', {**scope, 'request_key': 'project-ask',
            'form': {'title': 'Ask', 'explanation': 'Anything?', 'kind': 'question', 'selection_mode': 'none',
                     'notes_required': True}}, {'idempotency_key': new_id()}))['signoff']
        self.ok(self.signoffs.respond(replace(self.ctx, project_id=self.project, review_project_id=self.project),
            signoff['id'], proposal_revision=signoff['proposal_revision'], payload_hash=signoff['payload_hash'],
            expected_status_revision=signoff['status_revision'], idempotency_key=new_id(), notes='Do both'))

        def step(name, **args):
            return self.app.invoke(here, name, {**scope, 'signoff_id': signoff['id'], **args},
                                   {'idempotency_key': new_id()} if name != 'signoffs_get' else None)

        identity = self.ok(step('signoffs_get'))['signoff']['decision']['submission_id']
        claimed = self.ok(step('signoffs_submission_claim', submission_id=identity, handler_version='v1'))
        generation = claimed['submission']['processing']['generation']
        clause = self.ok(step('signoffs_submission_resolve', submission_id=identity, generation=generation,
            clauses=[{'kind': 'request', 'text': 'Do both'}]))['submission']['processing']['clauses'][0]
        args = {'submission_id': identity, 'generation': generation, 'clause_id': clause['id'], 'title': 'Do it',
                'evidence_key': 'artifact', 'evidence_requirement': 'Read it back',
                'next_check_at': '2099-01-01T00:00:00Z'}
        refused = step('signoffs_submission_track', task_id='second-work', **args)
        self.assertEqual(refused.error['code'], 'forbidden')
        self.assertIn('Second project', refused.error['message'])
        self.assertIn('only to its own project or to Global', refused.error['message'])
        self.assertEqual(self.count('task_outcomes'), 0)
        linked = self.ok(step('signoffs_submission_track', task_id='work', **args))
        self.assertEqual(linked['task']['id'], 'work')
        self.ok(step('signoffs_submission_handle', submission_id=identity, generation=generation,
                     dispositions=linked['submission']['processing']['dispositions']))

    def test_global_input_answered_by_a_reply_on_a_project_task(self):
        signoff, submission, generation = self.intake('Is the venue booked?')
        clause = submission['processing']['clauses'][0]
        answered = lambda reply: self.handle_op('handle', signoff, submission, generation=generation,
            dispositions=[{'clause_id': clause['id'], 'kind': 'answered',
                           'ref': {'type': 'task', 'id': 'project-work'}, 'reply_id': reply}])
        by_owner = self.reply(self.ctx, self.project, 'project-work')
        self.assertEqual(answered(by_owner).error['code'], 'validation_error')
        by_agent = self.reply(self.worker, self.project, 'project-work')
        handled = self.ok(answered(by_agent))
        self.assertEqual(handled['submission']['processing']['status'], 'handled')

    def test_only_ordubashy_answers_through_a_task_in_another_scope(self):
        peer = self.agent('session')
        signoff = self.ok(self.app.invoke(peer, 'signoffs_input_create', {'scope': 'global', 'request_key': 'peer-ask',
            'form': {'title': 'Ask', 'explanation': 'Anything?', 'kind': 'question', 'selection_mode': 'none',
                     'notes_required': True}}, {'idempotency_key': new_id()}))['signoff']
        self.ok(self.submit(signoff, notes='Is the venue booked?'))
        submission = self.read_submission(signoff, ctx=peer)
        claimed = self.ok(self.handle_op('claim', signoff, submission, ctx=peer, handler_version='peer-v1'))
        generation = claimed['submission']['processing']['generation']
        resolved = self.ok(self.handle_op('resolve', signoff, submission, ctx=peer, generation=generation,
            clauses=[{'kind': 'question', 'text': 'Is the venue booked?'}]))
        clause = resolved['submission']['processing']['clauses'][0]

        def answered(project, task_id):
            reply = self.reply(peer, project, task_id)
            return self.handle_op('handle', signoff, submission, ctx=peer, generation=generation,
                dispositions=[{'clause_id': clause['id'], 'kind': 'answered',
                               'ref': {'type': 'task', 'id': task_id}, 'reply_id': reply}])

        refused = answered(self.project, 'project-work')
        self.assertEqual(refused.error['code'], 'forbidden')
        self.assertIn('Only the current Ordubashy', refused.error['message'])
        self.assertIn('Example project', refused.error['message'])
        handled = self.ok(answered(None, 'work'))
        self.assertEqual(handled['submission']['processing']['status'], 'handled')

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


class OldCardResolveTests(unittest.TestCase):
    """``inbox_resolve`` on a project card whose Task has moved since the owner answered."""
    setUp = resolver.InboxResolveTests.setUp
    agent, coordinator, item, inbox_result, ok, call, work = (getattr(resolver.InboxResolveTests, name) for name in
        ('agent', 'coordinator', 'item', 'inbox_result', 'ok', 'call', 'work'))
    move, second_project = FollowupTests.move, FollowupTests.second_project

    def test_the_answer_is_recorded_on_the_moved_task_and_answered_there(self):
        here = dict(project_id=self.project, review_project_id=self.project)
        signoff = self.ok(self.app.invoke(replace(self.worker, **here), 'signoffs_input_create', {'scope': 'project',
            'request_key': new_id(), 'form': self.form, 'source': {'type': 'task', 'id': 'project-work',
            'project_id': self.project}}, {'idempotency_key': new_id()}))['signoff']
        self.ok(self.signoffs.respond(replace(self.ctx, **here), signoff['id'], proposal_revision=signoff['proposal_revision'],
            payload_hash=signoff['payload_hash'], expected_status_revision=signoff['status_revision'],
            idempotency_key=new_id(), notes='Book the venue. Is the room free?'))
        second = self.second_project(authorized=True)
        self.move('project-work', self.project, second)
        there = replace(self.worker, project_id=second, review_project_id=second)
        # Contexts the handling builds itself must see the new project too.
        self.policy.context_for = lambda principal_id, project_id=None, review_project_id=None, **_: replace(
            self.worker if principal_id == self.worker.principal_id else self.ctx,
            project_id=project_id, review_project_id=review_project_id)
        self.ok(self.app.invoke(there, 'tasks_comment', {'scope': 'project', 'task_id': 'project-work',
            'text': 'The room is free.', 'for_owner': True}, {'idempotency_key': new_id()}))
        with self.db.read() as uow:
            reply = uow.connection.execute('SELECT id FROM thread_messages WHERE recorder_id=?',
                                           (self.worker.principal_id,)).fetchone()[0]
        row = self.item(signoff['id'])
        self.event, self.version = row['id'], row['source_version']
        receipt = self.ok(self.call([self.work(task_id='project-work', text='Book the venue'),
                                     {'kind': 'answer', 'text': 'Is the room free?', 'reply_id': reply}], complete=True))
        self.assertEqual((receipt['event_state'], len(receipt['saved']), receipt['missing']), ('handled', 2, []))

if __name__ == '__main__':
    unittest.main()
