"""``inbox_resolve`` through the real Application, Signoff, Task and inbox operations. Synthetic data, no provider call."""
import json
import re
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from qorqut.domains.owner_inputs import OwnerInputs
from qorqut.inbox import lasting_rule
from qorqut.inbox.resolve import InboxResolve
from qorqut.intake_contracts import CompactReceipt, FullReceipt
from qorqut.transport.mcp_presentation import present
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.records import public_ids
from qorqut_operations.signoffs.dependencies import dependency_ended
from qorqut_operations.timeline import filing
import test_signoff_submissions as fixture

NEXT = '2099-01-01T00:00:00Z'


class InboxResolveTests(unittest.TestCase):
    agent = fixture.SubmissionTests.agent
    coordinator = fixture.SubmissionTests.coordinator
    post = fixture.SubmissionTests.post
    posted = fixture.SubmissionTests.posted
    respond = fixture.SubmissionTests.respond
    inbox_result = fixture.SubmissionTests.inbox_result
    item = fixture.SubmissionTests.item
    event_id = fixture.SubmissionTests.event_id
    submit = fixture.SubmissionTests.submit
    read_submission = fixture.SubmissionTests.read_submission
    handle_op = fixture.SubmissionTests.handle_op
    ok = fixture.SubmissionTests.ok

    def setUp(self):
        fixture.SubmissionTests.setUp(self)
        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        self.app.registry = self.registry = registry
        owner_inputs = OwnerInputs(NS(application=self.app, private_conversations=self.private))
        InboxResolve(self.inbox, self.signoffs, owner_inputs).register()
        if 'owner_conversation_get' not in {descriptor.name for descriptor in registry.installed()}:
            self.private.register(registry)
        registry.freeze()
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'",
                                   (self.worker.principal_id,))

    # ----- helpers -------------------------------------------------------------------------------------------------

    def intake(self, notes='Please do all of this.'):
        self.signoff = self.posted(self.worker)
        self.ok(self.submit(self.signoff, notes=notes))
        row = self.item(self.signoff['id'])
        self.event, self.version = row['id'], row['source_version']
        self.submission = self.read_submission(self.signoff)
        return self.submission

    def call(self, items=None, *, ctx=None, key=None, **args):
        given = {'scope': 'global', 'event_id': self.event, 'expected_version': self.version, **args}
        if items is not None:
            given['items'] = items
        return self.app.invoke(ctx or self.worker, 'inbox_resolve', {k: v for k, v in given.items() if v is not None},
                               {'idempotency_key': key or new_id()})

    def resolve(self, items=None, **args):
        """The receipt. With a refused item the answer is an error that names it, and ``why`` is its message."""
        result = self.call(items, **args)
        receipt = plain(result.data)
        self.assertIsNotNone(receipt, result.error)
        FullReceipt.model_validate(receipt)
        refused = [entry['clause'] for entry in receipt['missing'] + receipt['conflicts']]
        self.assertEqual((result.status, (result.error or {}).get('code')),
                         ('error', 'items_refused') if refused else ('ok', None), result.error)
        self.why = (result.error or {}).get('message', '')
        for clause in refused:
            self.assertIn(clause + ' (', self.why)
        return receipt

    def work(self, kind='track', text='Get the screenshots', **extra):
        target = {} if 'task_id' in extra else {'task': {'title': text}}
        return {'kind': kind, 'text': text, 'description': text, 'evidence_requirement': 'Read it back',
                'next_actor_id': self.worker.principal_id, 'next_check_at': NEXT, **target,
                **({'blocker': 'Needs the code'} if kind == 'blocker' else {}), **extra}

    def reply(self, text='Done as asked.'):
        self.ok(self.app.invoke(self.worker, 'tasks_comment', {'scope': 'global', 'task_id': 'work', 'text': text,
                                                              'for_owner': True}, {'idempotency_key': new_id()}))
        with self.db.read() as uow:
            return uow.connection.execute('SELECT id FROM thread_messages WHERE recorder_id=? ORDER BY rowid DESC LIMIT 1',
                                          (self.worker.principal_id,)).fetchone()[0]

    def ten(self):
        return [*(self.work(text=f'Track {n}') for n in range(4)), *(self.work('blocker', f'Blocked {n}') for n in range(2)),
                self.work('dependency', 'Wait for it', ref={'type': 'task', 'id': 'work'}),
                {'kind': 'answer', 'text': 'Asked a question', 'reply_id': self.reply()},
                {'kind': 'information', 'text': 'A fact'}, {'kind': 'information', 'text': 'Another fact'}]

    def count(self, table):
        with self.db.read() as uow:
            return uow.connection.execute('SELECT count(*) FROM ' + table).fetchone()[0]

    def state(self):
        return self.read_submission(self.signoff, self.submission['id'])['processing']

    def set_state(self, **values):
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE signoff_submission_state SET ' + ','.join(f'{name}=?' for name in values)
                                   + ' WHERE submission_id=?', (*values.values(), self.submission['id']))

    def delivery(self):
        with self.db.read() as uow:
            return uow.connection.execute('SELECT d.acknowledged_at FROM inbox_deliveries d JOIN signoff_submission_state s '
                'ON s.event_id=d.event_id WHERE s.submission_id=? AND d.agent_id=?',
                (self.submission['id'], self.worker.principal_id)).fetchone()[0]

    def refused(self, result, code):
        self.assertEqual((result.status, (result.error or {}).get('code')), ('error', code), result.error)
        return plain(result.error)

    # ----- one call ------------------------------------------------------------------------------------------------

    def test_plain_approval_is_handled_and_acknowledged_in_one_call(self):
        self.signoff = self.posted(self.worker, form={'kind': 'question', 'title': 'Approve?',
            'explanation': 'Choose one.', 'selection_mode': 'single',
            'choices': [{'id': 'approved', 'label': 'Approved', 'explanation': 'Approve the proposal.'},
                        {'id': 'declined', 'label': 'Declined', 'explanation': 'Decline the proposal.'}]})
        self.ok(self.submit(self.signoff, selected_choices=['approved']))
        row = self.item(self.signoff['id'])
        self.event, self.version = row['id'], row['source_version']
        self.submission = self.read_submission(self.signoff)
        self.assertFalse(self.submission['payload'].get('notes'))
        self.assertEqual(self.state()['status'], 'pending')
        self.assertIsNone(self.delivery())

        receipt = self.resolve([{'kind': 'information', 'text': 'Approved'}], complete=True)

        self.assertEqual((receipt['event_state'], len(receipt['saved'])), ('handled', 1))
        self.assertEqual(self.state()['status'], 'handled')
        self.assertIsNotNone(self.delivery())

    def test_ten_items_and_complete_are_handled_in_one_call(self):
        self.intake()
        items = self.ten()
        before = self.count('tasks')
        result = self.call(items, complete=True)
        receipt = self.ok(result)
        self.assertEqual((receipt['event_state'], len(receipt['saved']), receipt['remaining'], receipt['missing'],
                          receipt['conflicts']), ('handled', 10, [], [], []))
        self.assertEqual((self.count('task_outcomes'), self.count('tasks') - before), (7, 7))
        self.assertEqual(self.state()['status'], 'handled')
        self.assertIsNotNone(self.delivery())
        compact = present('inbox_resolve', result.to_dict())['data']
        self.assertLess(len(json.dumps(compact)), 4000)
        CompactReceipt.model_validate(compact)
        self.assertNotIn('Please do all of this', json.dumps(receipt))
        with self.db.read() as uow:
            states = [row[0] for row in uow.connection.execute('SELECT state FROM task_outcomes')]
        self.assertEqual(sorted(states), ['blocked'] * 2 + ['open'] * 5)

    def test_one_invalid_item_leaves_nine_saved_and_its_retry_finishes(self):
        self.intake()
        items = self.ten()
        del items[0]['next_check_at']
        receipt = self.resolve(items, complete=True)
        self.assertEqual((receipt['event_state'], len(receipt['saved']), receipt['remaining']), ('partial', 9, ['c1']))
        self.assertEqual(receipt['missing'], [{'clause': 'c1', 'kind': 'track', 'fields': ['next_check_at']}])
        self.assertIn('c1 (track): next_check_at must be a time still to come.', self.why)
        self.assertIsNone(self.delivery())
        again = {**self.work(text='Track 0'), 'clause': 'c1'}
        self.assertEqual(self.resolve([again])['event_state'], 'handled')
        self.assertEqual(self.count('task_outcomes'), 7)

    def test_without_complete_the_event_stays_partial(self):
        self.intake()
        self.assertEqual(self.resolve([{'kind': 'information', 'text': 'A fact'}])['event_state'], 'partial')
        state = self.state()
        self.assertEqual((state['status'], state['claimed_by'], state['lease_until']), ('pending', None, None))
        self.assertEqual(self.resolve(complete=True)['event_state'], 'handled')

    def test_a_repeat_adds_nothing_and_changed_content_conflicts(self):
        self.intake()
        items = [self.work(), self.work('blocker', 'Find the code'), {'kind': 'information', 'text': 'A fact'}]
        first = self.resolve(items)
        counts = self.count('tasks'), self.count('task_outcomes')
        self.assertEqual(self.resolve(items), first)
        changed = self.resolve([self.work(description='Publish them instead'),
                                self.work('blocker', 'Find the code', blocker='Something else')])
        self.assertEqual([entry['clause'] for entry in changed['conflicts']], ['c1', 'c2'])
        self.assertEqual(changed['saved'], first['saved'])
        self.assertEqual((self.count('tasks'), self.count('task_outcomes')), counts)

    def test_no_items_returns_the_receipt_and_only_there_the_closing_call(self):
        self.intake()
        before = self.state()
        receipt = self.resolve()
        self.assertEqual((receipt['event_state'], receipt['saved']), ('open', []))
        self.assertEqual(self.state(), before)
        call = receipt['next_action']
        self.assertEqual((call['tool'], call['arguments']['complete'], call['arguments']['expected_version']),
                         ('inbox_resolve', True, self.version))
        closed = self.ok(self.app.invoke(self.worker, call['tool'], call['arguments'], {'idempotency_key': new_id()}))
        self.assertEqual(closed['event_state'], 'handled')
        self.assertNotIn('next_action', closed)

    def test_complete_alone_closes_no_unrecorded_message(self):
        self.intake()
        self.assertEqual(self.resolve(complete=True)['event_state'], 'open')
        self.assertEqual(self.state()['status'], 'pending')

    def test_a_request_is_not_closed_as_information(self):
        self.intake()
        self.resolve([{**self.work(), 'next_check_at': 'never'}])
        receipt = self.resolve([{'kind': 'information', 'clause': 'c1'}], complete=True)
        self.assertEqual((receipt['event_state'], receipt['remaining'], len(receipt['conflicts'])), ('partial' if receipt['saved'] else 'open', ['c1'], 1))

    # ----- recovery ------------------------------------------------------------------------------------------------

    def clauses(self, count):
        identity = self.submission['id']
        return json.dumps([{'kind': 'request', 'text': f'Ask {n}', 'id': f'{identity}:{n}', 'followup_key': f'{identity}:{n}'}
                           for n in range(count)])

    def test_ten_stored_clauses_with_an_expired_lease_are_recovered_by_one_call(self):
        self.intake()
        self.set_state(status='processing', generation=1, claimed_by=self.worker.principal_id,
                       lease_until='2020-01-01T00:00:00.000000Z', clauses_json=self.clauses(10))
        receipt = self.resolve([{**self.work(text=f'Ask {n}'), 'clause': f'c{n + 1}'} for n in range(10)], complete=True)
        self.assertEqual((receipt['event_state'], len(receipt['saved'])), ('handled', 10))
        self.assertEqual(len(self.state()['clauses']), 10)

    def test_an_older_tracked_clause_is_kept_and_the_event_finished(self):
        self.intake()
        claimed = self.ok(self.handle_op('claim', self.signoff, self.submission, handler_version='old'))['submission']
        generation = claimed['processing']['generation']
        clause = self.ok(self.handle_op('resolve', self.signoff, self.submission, generation=generation,
            clauses=[{'kind': 'request', 'text': 'Ask'}]))['submission']['processing']['clauses'][0]
        self.ok(self.handle_op('track', self.signoff, self.submission, generation=generation, clause_id=clause['id'],
            title='Ask', evidence_key='x', evidence_requirement='Read it back', next_check_at=NEXT))
        live = self.refused(self.call(complete=True), 'submission_claimed')
        self.assertTrue(live['retryable'])
        self.assertEqual(self.state()['generation'], generation)
        self.set_state(lease_until='2020-01-01T00:00:00.000000Z')
        tasks = self.count('tasks')
        receipt = self.resolve(complete=True)
        self.assertEqual((receipt['event_state'], receipt['saved'][0]['kind']), ('handled', 'track'))
        self.assertEqual(self.count('tasks'), tasks)

    def test_a_missed_clause_reopens_a_handled_event_and_replays_nothing(self):
        self.intake()
        self.resolve([self.work()], complete=True)
        tasks = self.count('tasks')
        bad = self.resolve([self.work(text='Missed', next_actor_id=new_id())])
        self.assertEqual((bad['event_state'], bad['remaining'], bad['missing'][0]['fields']),
                         ('partial', ['c2'], ['next_actor_id']))
        self.assertEqual(self.count('tasks'), tasks)
        self.assertEqual(self.resolve([self.work(text='Missed')])['event_state'], 'handled')
        self.assertEqual(self.count('tasks'), tasks + 1)

    def test_a_reopened_clause_takes_a_new_record_beside_a_kept_one(self):
        self.intake()
        wait = self.work('dependency', 'Wait for it', ref={'type': 'task', 'id': 'work'})
        self.resolve([self.work('blocker', 'Find the code'), wait], complete=True)
        with self.db.transaction() as uow:
            dependency_ended(uow, ref_type='task', ref_id='work', good=False, actor_id=None)
        detail = self.ok(self.app.invoke(self.worker, 'inbox_list', {'scope': 'global', 'event_id': self.event}))
        self.assertEqual([(ask['clause'], ask['kind']) for ask in detail['asks']], [('c2', 'dependency')])
        self.assertEqual(self.resolve()['event_state'], 'needs_attention')
        # A second open Task of the same title is refused; the reason says to link the one that exists.
        second = self.resolve([{**wait, 'clause': 'c2'}])
        task = re.search(r'link it with task_id (\w+),', second['conflicts'][0]['reason'])[1]
        again = self.resolve([{**self.work('dependency', 'Wait for it', ref={'type': 'task', 'id': 'work'}, task_id=task),
                               'clause': 'c2'}])
        self.assertEqual((again['conflicts'], again['event_state']), ([], 'handled'))
        with self.db.read() as uow:
            keys = [row[0] for row in uow.connection.execute("SELECT outcome_key FROM task_outcomes "
                                                           "WHERE outcome_key LIKE '%:dependency%' ORDER BY length(outcome_key)")]
        self.assertEqual(keys[1], keys[0] + ':2')

    # ----- refusals ------------------------------------------------------------------------------------------------

    def test_a_refused_call_saves_nothing(self):
        self.intake()
        before = self.state()
        items = [{'kind': 'information', 'text': 'A fact'}]
        for version in (None, self.version + 1):
            error = self.refused(self.call(items, expected_version=version), 'stale_version')
            self.assertEqual((error['details']['current_version'], error['details']['cause']), (self.version, 'revision_conflict'))
        self.refused(self.call(items, ctx=self.agent('session')), 'not_found')
        self.refused(self.call([{'kind': 'information'}]), 'validation_error')
        self.refused(self.call([{'kind': 'information', 'text': 'A fact', 'blocker': 'No'}]), 'validation_error')
        self.refused(self.call(items, source={'kind': 'owner_chat', 'id': 'chat:x'}), 'validation_error')
        self.refused(self.call(items, event_id=None, expected_version=None), 'validation_error')
        self.assertEqual(self.state(), before)
        self.assertEqual(self.count('intake_ledger'), 0)

    # ----- a lasting rule in his words -----------------------------------------------------------------------------

    def test_a_lasting_rule_in_his_words_is_pointed_out_once_and_refuses_nothing(self):
        self.intake(notes='Looks right. From now on send me one summary a day.')
        # The call that says it may also hold a refused item, and then answers as an error.
        result = self.call([{'kind': 'information', 'text': 'Approved'}, {'kind': 'result', 'text': 'Sent'}])
        first = plain(result.data)
        self.assertEqual((result.status, [entry['clause'] for entry in first['missing']]), ('error', ['c2']))
        self.assertIn('"From now on send me one summary a day."', first['lasting_rule'])
        self.assertNotIn('Looks right', first['lasting_rule'])
        self.assertEqual(present('inbox_resolve', result.to_dict())['data']['lasting_rule'], first['lasting_rule'])
        self.assertNotIn('lasting_rule', self.resolve([{'kind': 'information', 'clause': 'c1'}]))
        answered = self.resolve([{'kind': 'information', 'clause': 'c1', 'rule': {'one_time': True}}])
        self.assertEqual((answered['remaining'], answered['conflicts']), (['c2'], []))
        self.assertEqual(self.state()['dispositions'][0]['rule'], {'one_time': True})

    def test_an_item_says_where_the_rule_went_and_only_to_something_filed(self):
        self.intake(notes='Never post on weekends.')
        with self.db.transaction() as uow:
            [decision] = filing.write(uow.connection, {'type': 'task', 'id': 'work', 'project_id': None},
                                      [{'action': 'add', 'kind': 'decision', 'text': 'Post on weekdays only'}], [],
                                      created_by=self.worker.principal_id, at='2026-11-02T00:00:00.000000Z')['entries']
            shown = public_ids.public_for(uow.connection, decision, 'timeline')
        for unfiled in ('made-up', self.signoff['id']):
            receipt = self.resolve([{**self.work(), 'rule': {'id': unfiled}}] if unfiled == 'made-up' else
                                   [{**self.work(), 'clause': 'c1', 'rule': {'id': unfiled}}])
            self.assertEqual(receipt['missing'], [{'clause': 'c1', 'kind': 'track', 'fields': ['rule']}])
            self.assertNotIn('lasting_rule', receipt)
        self.assertEqual(self.count('task_outcomes'), 0)
        # A tracked record that also says where its rule went still passes the check against its Task.
        done = self.resolve([{**self.work(), 'clause': 'c1', 'rule': {'id': shown}}], complete=True)
        self.assertEqual(done['event_state'], 'handled')
        self.assertEqual(self.state()['dispositions'][0]['rule'], {'id': decision})
        self.assertEqual(self.resolve([{**self.work(), 'clause': 'c1'}])['conflicts'], [])
        self.refused(self.call([{'kind': 'information', 'text': 'A fact', 'rule': {}}]), 'validation_error')

    def test_the_older_handling_tool_keeps_where_a_rule_went(self):
        self.intake()
        self.resolve([{'kind': 'information', 'text': 'A fact', 'rule': {'one_time': True}}])
        generation = self.ok(self.handle_op('claim', self.signoff, self.submission,
                                            handler_version='old'))['submission']['processing']['generation']
        [clause] = self.ok(self.handle_op('resolve', self.signoff, self.submission, generation=generation,
                                          clauses=[{'kind': 'informational', 'text': 'A fact'}]))['submission']['processing']['clauses']
        self.ok(self.handle_op('handle', self.signoff, self.submission, generation=generation,
                               dispositions=[{'clause_id': clause['id'], 'kind': 'no_action', 'reason': 'A fact'}]))
        self.assertEqual((self.state()['status'], self.state()['dispositions'][0]['rule']), ('handled', {'one_time': True}))

    def test_only_clear_words_of_the_owners_own_count_as_a_rule(self):
        for said in ('Always send the link.', 'Please never post on Sundays.', 'By default use the small model.',
                     "Don't ask me about fonts.", 'New rule for now: no posting.', 'No more long letters.',
                     'i dont want to be told about labels', 'Do this until I say otherwise.', 'I never want to see it again.'):
            self.assertIsNotNone(lasting_rule.quoted([said]), said)
        for said in ('Never mind, send it.', 'He never got your question.', 'It always fails here.', "Don't send this one.",
                     'As always, thanks.', 'Do we always need a video?', 'Do not ask me this time, just send it.',
                     'Send no more than five.', '> always use the metric units', 'Toujours envoyer le lien.',
                     '[In reply to your earlier message x: "I will always ask first."]\nyes',
                     '<pasted_content id="ab">\nAlways wear a helmet.\n</pasted_content id="ab">\nsee this',
                     '[Audio file saved: /x (audio/mpeg, 1 MB), transcribed automatically. It may contain mistakes.]\n'
                     'We never ship late.'):
            self.assertIsNone(lasting_rule.quoted([said]), said)
        self.assertIsNotNone(lasting_rule.quoted(['[Voice note 0:05, transcribed automatically.]\nAlways call first.']))

    # ----- another agent -------------------------------------------------------------------------------------------

    def test_a_worker_answers_its_own_signoff_and_is_refused_a_track(self):
        peer = self.agent('session')
        signoff = self.posted(peer, form={'kind': 'question', 'title': 'Which copy?', 'explanation': 'Choose one.'})
        self.ok(self.submit(signoff, notes='The signed one. Is it scanned?'))
        row = next(row for row in self.ok(self.app.invoke(peer, 'inbox_list', {'scope': 'global'}))['items']
                   if row['submission_id'])
        self.event, self.version = row['id'], row['source_version']
        receipt = self.resolve([self.work(text='Use the signed copy')], ctx=peer)
        self.assertIn('Only the current Ordubashy', receipt['conflicts'][0]['reason'])
        self.assertEqual((receipt['remaining'], self.count('task_outcomes')), (['c1'], 0))
        note = self.ok(self.app.invoke(peer, 'signoffs_comment', {'scope': 'global', 'signoff_id': signoff['id'],
            'text': 'Yes, it is scanned.'}, {'idempotency_key': new_id()}))['note']
        other = self.posted(peer, key='other', form={'kind': 'question', 'title': 'Send it?', 'explanation': 'Yes or no.'})
        receipt = self.resolve([{'kind': 'answer', 'clause': 'c1', 'reply_id': note['id']},
                                {'kind': 'dependency', 'text': 'Send it', 'ref': {'type': 'signoff', 'id': signoff['id']}}],
                               ctx=peer, complete=True)
        self.assertEqual((receipt['event_state'], receipt['missing'][0]['fields']), ('partial', ['ref']))
        receipt = self.resolve([{'kind': 'dependency', 'clause': 'c2', 'ref': {'type': 'signoff', 'id': other['id']}}], ctx=peer)
        self.assertEqual((receipt['event_state'], [saved['kind'] for saved in receipt['saved']]),
                         ('handled', ['answer', 'dependency']))

    def test_a_refused_call_answers_the_same_again_and_keeps_what_it_saved(self):
        self.intake()
        items = [{'kind': 'information', 'text': 'A fact'},
                 {'kind': 'result', 'text': 'Send the lease', 'evidence': {'kind': 'action', 'id': 'made-up'}}]
        first, again = (self.call(items, key='same', complete=True) for _ in range(2))
        self.assertEqual((first.status, first.data['event_state'], len(first.data['saved'])), ('error', 'partial', 1))
        self.assertEqual((again.status, plain(again.error), plain(again.data)), ('error', plain(first.error), plain(first.data)))
        self.assertEqual((len(self.state()['dispositions']), self.delivery()), (1, None))

    def test_a_to_read_card_answers_and_is_kept_as_the_place_of_the_answer(self):
        self.intake()
        report = self.posted(self.worker, key='report')
        receipt = self.resolve([{'kind': 'answer', 'text': 'Is it online', 'reply_id': report['id']}], complete=True)
        self.assertEqual(receipt['event_state'], 'handled')
        self.assertEqual(self.state()['dispositions'][0]['ref'], {'type': 'signoff', 'id': report['id']})

    def test_three_refusals_need_attention_until_a_valid_write(self):
        self.intake()
        item = {'kind': 'result', 'text': 'Send the lease', 'evidence': {'kind': 'reply', 'id': new_id()}}
        states = [self.resolve([item])['event_state'] for _ in range(3)]
        self.assertEqual(states, ['open', 'open', 'needs_attention'])
        done = {'kind': 'result', 'clause': 'c1', 'evidence': {'kind': 'reply', 'id': self.reply()}}
        receipt = self.resolve([done], complete=True)
        self.assertEqual((receipt['event_state'], receipt['saved'][0]['kind']), ('handled', 'result'))

    def test_a_task_out_of_reach_states_the_rule(self):
        self.intake()
        receipt = self.resolve([self.work(task_id='no-such-task'), self.work(text='Closed', task_id='work', next_check_at='never')])
        self.assertIn('Rule:', receipt['conflicts'][0]['reason'])
        self.assertEqual(receipt['missing'], [{'clause': 'c2', 'kind': 'track', 'fields': ['next_check_at']}])

    def test_an_unexpected_failure_rolls_back_the_whole_call(self):
        self.intake()
        before, actual = self.state(), self.signoffs.submission_tasks.bind

        def fail(*args, **kwargs):
            actual(*args, **kwargs)
            raise RuntimeError('crash')
        with patch.object(self.signoffs.submission_tasks, 'bind', side_effect=fail):
            try:
                self.assertEqual(self.call([{'kind': 'information', 'text': 'A fact'}, self.work()]).status, 'error')
            except RuntimeError:
                pass
        self.assertEqual(self.state(), before)

    def test_the_server_retries_a_moved_revision_three_times(self):
        self.intake()
        calls = []

        def moved(*args, **kwargs):
            calls.append(1)
            raise DomainError('revision_conflict', 'Resource changed')
        with patch.object(self.signoffs.submission_tasks, 'bind', side_effect=moved):
            error = self.refused(self.call([self.work()]), 'revision_conflict')
        self.assertEqual((len(calls), error['retryable']), (4, True))
        self.assertEqual(self.state()['status'], 'pending')

    def test_a_settled_task_with_a_pending_signoff_is_refused(self):
        self.intake()
        self.post(self.worker, key='still-pending')
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET status='done' WHERE id='work'")
        receipt = self.resolve([self.work(task_id='work')])
        self.assertEqual((receipt['saved'], receipt['missing'][0]['fields']), ([], ['task_id']))

    # ----- an event with no owner message --------------------------------------------------------------------------

    def test_a_notification_is_acknowledged_without_items(self):
        with self.db.transaction() as uow:
            event = uow.connection.execute(
                "INSERT INTO inbox_events(project_id,source_type,source_id,event_type,summary,visibility_json,created_at) "
                "VALUES(NULL,'tasks','work','updated','Example work','{}','2026-11-01T00:00:00Z')").lastrowid
            uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)',
                                   (self.worker.principal_id, event))
        self.event, self.version = event, None
        self.refused(self.call([{'kind': 'information', 'text': 'A fact'}]), 'validation_error')
        self.assertEqual(self.resolve()['event_state'], 'handled')
        with self.db.read() as uow:
            self.assertIsNotNone(uow.connection.execute('SELECT acknowledged_at FROM inbox_deliveries WHERE event_id=?',
                                                        (event,)).fetchone()[0])


if __name__ == '__main__':
    unittest.main()
