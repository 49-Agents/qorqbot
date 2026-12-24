"""The review of timeline filings that a permission setting holds for the owner: applied by itself on approval, stale ones
conflict. Without such a setting a filing is applied at once."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from uuid import uuid4

from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import PolicyDecision, plain
from qorqut_operations.signoffs import ABSENT, SignoffPorts
from qorqut_operations.signoffs.service import SignoffService
from qorqut_operations.storage.locks import LockPaths

from qorqut.composition.policy import resolve_operation_policy
from qorqut.domains.timeline import NO_GLOBAL, NO_GLOBAL_ANSWER, REVIEW_NOTICE, Timeline
from qorqut.domains.timeline_owner import TimelineOwner
from qorqut.inbox.private_conversations import PrivateConversations
from qorqut.signoffs.ports import HostExecution, HostInputSources, HostPeers, HostReferences, HostTasks

from test_single_source import Fixture

DAY = '2026-11-13T10:00:00.000000Z'


class TimelineReviewTests(Fixture):
    def setUp(self):
        super().setUp()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        # The review service over the same store. A permission setting holds every filing for the owner here; the declared
        # standing mode, allow, is what ``test_a_filing_is_applied_at_once_unless_a_permission_setting_holds_it`` shows.
        self.modes = {'timeline_file': 'signoff'}
        self.app.policy.resolve = self.decide
        ports = SignoffPorts(execution=HostExecution(), peers=HostPeers(), tasks=HostTasks(), references=HostReferences(),
                             platform=ABSENT, email=ABSENT, management=ABSENT, focus=ABSENT, sources=HostInputSources())
        self.signoffs = SignoffService(self.db, ports, locks=LockPaths.under(Path(folder.name) / 'locks'))
        self.app.signoffs = self.signoffs
        self.app.private_conversations = PrivateConversations(NS(app=self.app, domains=NS(tasks=self.tasks)))
        self.signoffs.bind(self.app)
        for descriptor in self.signoffs.contribution().descriptors:
            if descriptor.name == 'signoffs_input_create':
                self.registry.register(descriptor)
        self.tool = Timeline(NS(application=self.app, registry=self.registry)).register()
        self.owner_view = TimelineOwner(NS(application=self.app, registry=self.registry, timeline=self.tool)).register()
        self.work = self.task(self.lead, 'Pay creators')
        self.item = {'type': 'task', 'id': self.work['id'], 'project_id': None}
        patcher = patch('qorqut.domains.timeline.timestamp', lambda: DAY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def decide(self, ctx, descriptor, targets, uow):
        mode = self.modes.get(descriptor.name) or descriptor.default_mode or 'allow'
        return PolicyDecision(mode, 'synthetic', {'global_capability': descriptor.global_capability} if descriptor.global_capability else {})

    def ctx(self, who):
        found = super().ctx(who)
        return replace(found, source='dashboard') if who == self.owner else found

    # -- calls -----------------------------------------------------------------------------------------------------

    def file(self, changes, **more):
        return self.app.invoke(self.ctx(self.lead), 'timeline_file', {'scope': 'global', 'item': self.item, 'changes': changes, **more},
                               {'idempotency_key': str(uuid4())})

    def held(self, changes, **more):
        result = self.file(changes, **more)
        self.assertEqual(result.status, 'signoff_required', result.to_dict())
        return plain(result.signoff)

    def decision(self, signoff, kind, feedback=None):
        with self.db.read() as uow:
            row = self.signoffs._row(self.ctx(self.owner), signoff['id'], uow)
        return self.signoffs.review(self.ctx(self.owner), signoff['id'], decision=kind, proposal_revision=row['proposal_revision'],
                                    payload_hash=row['payload_hash'], expected_status_revision=row['status_revision'],
                                    idempotency_key=str(uuid4()), feedback=feedback)

    def approve(self, signoff):
        result = self.decision(signoff, 'approve')
        if result.status == 'accepted':
            self.signoffs.run_one(signoff['id'])
        return result

    def state_of(self, signoff):
        return self.rows('SELECT state FROM signoffs WHERE id=?', signoff['id'])[0][0]

    def count(self, table='timeline_entries'):
        return self.rows(f'SELECT COUNT(*) FROM {table}')[0][0]

    def add(self, kind, text):
        signoff = self.held([{'action': 'add', 'kind': kind, 'text': text}])
        self.assertEqual(self.approve(signoff).status, 'accepted')
        return self.rows('SELECT id FROM timeline_entries WHERE text=?', text)[0][0]

    def get(self, who, **more):
        return self.app.invoke(self.ctx(who), 'timeline_get', {'scope': 'global', 'item': self.item, **more}, {})

    # -- hold, approve, reject -------------------------------------------------------------------------------------

    def asked(self, text):
        """A question an older filing left open: a new question is a question Signoff, so it is written as storage holds it."""
        from qorqut_operations.timeline import filing
        with self.db.transaction() as uow:
            filing.write(uow.connection, self.item, [{'action': 'ask', 'text': text, 'blocking': False}], [], created_by=self.lead, at=DAY)

    def test_a_filing_is_held_and_the_coordinator_is_told_it_went_to_review(self):
        result = self.file([{'action': 'add', 'kind': 'decision', 'text': 'One provider only.'}],
                           sources=[{'quote': 'Pay one provider only.', 'ref': 'thread:1'}])
        self.assertEqual((result.status, result.to_dict()['warnings']), ('signoff_required', [REVIEW_NOTICE]))
        self.assertIn("Submitted for the owner's review", REVIEW_NOTICE)
        self.assertIn('do not file it again', REVIEW_NOTICE)
        self.assertIn("applied at once, without the owner's review", self.registry.get('timeline_file').description)
        self.assertEqual((self.count(), self.count('timeline_questions')), (0, 0))
        self.assertEqual(self.state_of(plain(result.signoff)), 'pending')

    def test_an_approval_files_it_by_itself_as_the_coordinator(self):
        signoff = self.held([{'action': 'add', 'kind': 'goal', 'text': 'Pay every creator.'}],
                            sources=[{'quote': 'Pay everyone.', 'ref': 'thread:1'}])
        self.assertEqual(self.approve(signoff).status, 'accepted')
        self.assertEqual(self.state_of(signoff), 'applied')
        self.assertEqual(self.rows('SELECT text,created_by,created_at,sources_json FROM timeline_entries'),
                         [('Pay every creator.', self.lead, DAY, '[{"quote": "Pay everyone.", "ref": "thread:1"}]')])

    def test_a_rejection_writes_nothing_and_the_filing_ends_rejected(self):
        signoff = self.held([{'action': 'add', 'kind': 'fact', 'text': 'Not true.'}])
        result = self.decision(signoff, 'reject', 'Not true.')
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual((self.state_of(signoff), self.count()), ('rejected', 0))
        with self.db.read() as uow:
            self.assertEqual(self.signoffs._row(self.ctx(self.owner), signoff['id'], uow)['proposer_principal_id'], self.lead)

    # -- stale filings ---------------------------------------------------------------------------------------------

    def test_two_filings_removing_one_entry_the_second_conflicts(self):
        entry = self.add('decision', 'Old rule.')
        first = self.held([{'action': 'remove', 'entry_id': entry}])
        second = self.held([{'action': 'remove', 'entry_id': entry, 'reason': 'Again.'}])
        self.assertEqual(self.approve(first).status, 'accepted')
        late = self.decision(second, 'approve')
        self.assertEqual((late.status, self.state_of(second)), ('error', 'conflicted'))
        self.assertEqual(self.rows("SELECT action FROM timeline_entries WHERE removes_id=?", entry), [('remove',)])

    def test_two_removals_approved_together_before_either_applies_the_second_does_not_apply(self):
        entry = self.add('decision', 'Old rule.')
        # Two filings that differ only in their reason: the same changes twice are refused when the second is filed.
        first = self.held([{'action': 'remove', 'entry_id': entry}])
        second = self.held([{'action': 'remove', 'entry_id': entry, 'reason': 'Replaced.'}])
        self.assertEqual((self.decision(first, 'approve').status, self.decision(second, 'approve').status), ('accepted', 'accepted'))
        self.signoffs.run_one(first['id'])
        self.signoffs.run_one(second['id'])
        self.assertEqual((self.state_of(first), self.state_of(second)), ('applied', 'conflicted'))
        self.assertEqual(self.rows('SELECT COUNT(*) FROM timeline_entries WHERE removes_id=?', entry), [(1,)])

    def test_two_filings_answering_one_question_the_second_conflicts(self):
        self.asked('Which currency?')
        question = self.rows('SELECT id FROM timeline_questions')[0][0]
        answer = {'action': 'answer', 'question_id': question, 'kind': 'decision', 'text': 'Dollars.'}
        first, second = self.held([answer]), self.held([{'action': 'drop', 'question_id': question}])
        self.assertEqual(self.approve(first).status, 'accepted')
        self.assertEqual((self.decision(second, 'approve').status, self.state_of(second)), ('error', 'conflicted'))
        self.assertEqual(self.rows('SELECT state FROM timeline_questions'), [('answered',)])

    def test_add_only_filings_apply_in_any_order(self):
        first = self.held([{'action': 'add', 'kind': 'fact', 'text': 'One.'}])
        second = self.held([{'action': 'add', 'kind': 'fact', 'text': 'Two.'}, {'action': 'add', 'kind': 'goal', 'text': 'Goal.'}])
        self.assertEqual((self.approve(second).status, self.approve(first).status), ('accepted', 'accepted'))
        self.assertEqual([self.state_of(first), self.state_of(second)], ['applied', 'applied'])
        self.assertEqual(self.count(), 3)

    # -- no review unless a permission setting asks for one ---------------------------------------------------------

    def test_a_filing_is_applied_at_once_unless_a_permission_setting_holds_it(self):
        registry = self.registry
        self.assertEqual(registry.get('timeline_file').default_mode, 'allow')
        declared = resolve_operation_policy('timeline_file', {}, {}, registry, role_id='ordubashy', scope='global')
        self.assertEqual(declared.mode, 'allow')
        override = resolve_operation_policy('timeline_file', {}, {'timeline_file': 'signoff'}, registry, role_id='ordubashy', scope='global')
        self.assertEqual(override.mode, 'signoff')
        del self.modes['timeline_file']
        result = self.file([{'action': 'add', 'kind': 'fact', 'text': 'Direct.'}])
        self.assertEqual((result.status, result.to_dict()['warnings']), ('ok', []), result.to_dict())
        self.assertEqual((self.count(), self.count('signoffs')), (1, 0))

    # -- what timeline_get shows -----------------------------------------------------------------------------------

    def test_the_coordinator_and_the_owner_see_filings_waiting_and_other_agents_do_not(self):
        held = self.add('fact', 'Held earlier.')
        waiting = self.held([{'action': 'add', 'kind': 'decision', 'text': 'Pay in dollars.'},
                             {'action': 'remove', 'entry_id': held}])
        result = self.get(self.lead)
        self.assertEqual(result.status, 'ok', result.to_dict())
        data = plain(result.data)
        self.assertEqual([(row['id'], row['state']) for row in data['waiting_for_review']], [(waiting['id'], 'pending')])
        self.assertEqual([line['action'] for line in data['waiting_for_review'][0]['changes']], ['add', 'remove'])
        self.assertIn('do not file them again', data['text'])
        self.assertIn('Add decision: Pay in dollars.', data['text'])
        self.assertIn('Remove fact: Held earlier.', data['text'])
        # The owner's own read (a dashboard reader, not an agent tool) sees them too.
        with self.db.read() as uow:
            self.assertEqual([row['id'] for row in self.tool.waiting(self.ctx(self.owner), self.item, uow)], [waiting['id']])
            self.assertEqual(self.tool.waiting(self.ctx(self.worker), self.item, uow), [])
        other = self.get(self.worker)
        self.assertNotIn('waiting_for_review', plain(other.data) if other.status == 'ok' else {})
        if other.status == 'ok':
            self.assertNotIn('Pay in dollars.', plain(other.data)['text'])
        # Approved and not applied yet, it is still not on the timeline, so it stays listed until the service has applied it.
        self.assertEqual(self.decision(waiting, 'approve').status, 'accepted')
        self.assertEqual(self.state_of(waiting), 'approved')
        listed = plain(self.get(self.lead).data)['waiting_for_review']
        self.assertEqual([(row['id'], row['state']) for row in listed], [(waiting['id'], 'approved')])
        self.signoffs.run_one(waiting['id'])
        self.assertEqual(self.state_of(waiting), 'applied')
        self.assertNotIn('waiting_for_review', plain(self.get(self.lead).data))

    def test_the_same_changes_are_not_held_twice(self):
        changes = [{'action': 'add', 'kind': 'decision', 'text': 'Pay in dollars.'}]
        first = self.held(changes)
        again = self.file(changes)
        self.assertEqual((again.status, again.error['code']), ('error', 'validation_error'), again.to_dict())
        self.assertIn('already wait', again.error['message'])
        self.assertEqual(self.count('signoffs'), 1)
        # Other changes on the same item are held as usual, and once the first is rejected the same words can be filed again.
        self.held([{'action': 'add', 'kind': 'decision', 'text': 'Pay in euros.'}])
        self.assertEqual(self.decision(first, 'reject', 'Not yet.').status, 'ok')
        self.held(changes)

    def test_a_pending_filing_on_another_item_is_not_listed(self):
        other = self.task(self.lead, 'Other work')
        self.app.invoke(self.ctx(self.lead), 'timeline_file', {'scope': 'global', 'changes': [{'action': 'add', 'kind': 'fact', 'text': 'x'}],
                        'item': {'type': 'task', 'id': other['id'], 'project_id': None}}, {'idempotency_key': str(uuid4())})
        self.assertNotIn('waiting_for_review', plain(self.get(self.lead).data))

    def test_the_card_carries_the_texts_a_removal_and_an_answer_name(self):
        entry = self.add('fact', 'Hold cleared.')
        self.asked('Which currency?')
        question = self.rows('SELECT id FROM timeline_questions')[0][0]
        signoff = self.held([{'action': 'remove', 'entry_id': entry}, {'action': 'answer', 'question_id': question, 'kind': 'fact', 'text': 'Dollars.'}])
        with self.db.read() as uow:
            preview = self.signoffs._row(self.ctx(self.owner), signoff['id'], uow)['preview_json']
        fields = {field['path']: field['after'] for field in preview['changes'][0]['fields']}
        self.assertEqual((fields['item_title'], fields['item_type']), ('Pay creators', 'task'))
        self.assertEqual(preview['title'], 'File on the timeline of task "Pay creators"')
        self.assertEqual([(line['action'], line.get('text'), line.get('question')) for line in fields['changes']],
                         [('remove', 'Hold cleared.', None), ('answer', 'Dollars.', 'Which currency?')])



    # -- an open question is a question Signoff --------------------------------------------------------------------

    def ask(self, title, source=None, blocking=False, key=None, **form):
        args = {'scope': 'global', 'request_key': key or str(uuid4()),
                'form': {'title': title, 'explanation': 'Which one?', 'kind': 'question', 'selection_mode': 'single',
                         'choices': [{'id': 'usd', 'label': 'Dollars', 'explanation': 'Pay in dollars.'},
                                     {'id': 'local', 'label': 'Local', 'explanation': 'Pay in local currency.'}], **form}}
        if source is not False:
            args['source'] = source or self.item
        if blocking:
            args['attention'] = {'blocking': True, 'reason': 'Payments wait for it.'}
        result = self.app.invoke(self.ctx(self.lead), 'signoffs_input_create', args, {'idempotency_key': str(uuid4())})
        self.assertEqual(result.status, 'ok', result.to_dict())
        return plain(result.data)['signoff']

    def respond(self, signoff, **answer):
        with self.db.read() as uow:
            row = self.signoffs._row(self.ctx(self.owner), signoff['id'], uow)
        result = self.signoffs.respond(self.ctx(self.owner), signoff['id'], proposal_revision=row['proposal_revision'],
                                       payload_hash=row['payload_hash'], expected_status_revision=row['status_revision'],
                                       idempotency_key=str(uuid4()), **answer)
        self.assertEqual(result.status, 'ok', result.to_dict())

    def file_answer(self, signoff, text='Pay in dollars.', kind='decision', who=None, **more):
        return self.app.invoke(self.ctx(who or self.lead), 'timeline_file_answer',
                               {'scope': 'global', 'signoff_id': signoff['id'], 'kind': kind, 'text': text, **more},
                               {'idempotency_key': str(uuid4())})

    def view(self, item=None):
        ctx = replace(self.ctx(self.owner), source='dashboard')
        result = self.app.invoke(ctx, 'timeline_view', {'scope': 'global', 'item': item or self.item}, {})
        self.assertEqual(result.status, 'ok', result.to_dict())
        return plain(result.data)

    def test_the_view_lists_the_pending_question_signoffs_asked_about_the_item_blocking_first(self):
        self.asked('Asked on the timeline before?')
        later = self.ask('Which currency?')
        first = self.ask('Which bank?', blocking=True)
        other = self.task(self.lead, 'Other work')
        self.ask('Elsewhere?', source={'type': 'task', 'id': other['id'], 'project_id': None})
        unlinked = self.ask('Global rule?', source=False)
        questions = self.view()['state']['questions']
        self.assertEqual([(row['text'], row['blocking'], row.get('signoff_id')) for row in questions],
                         [('Which bank?', True, first['id']), ('Which currency?', False, later['id']),
                          ('Asked on the timeline before?', False, None)])
        # A question asked about no Task or Project belongs to no timeline: Global has none, and no view lists it.
        for item in (self.item, {'type': 'task', 'id': other['id'], 'project_id': None}):
            self.assertNotIn('Global rule?', [row['text'] for row in self.view(item)['state']['questions']])
        gone = self.app.invoke(replace(self.ctx(self.owner), source='dashboard'), 'timeline_view',
                               {'scope': 'global', 'item': {'type': 'global', 'id': 'global', 'project_id': None}}, {})
        self.assertEqual((gone.status, gone.error['code']), ('error', 'not_found'), gone.to_dict())
        # Answered, it leaves the list; the timeline itself holds no question for it.
        self.respond(first, selected_choices=['usd'])
        self.assertEqual([row['text'] for row in self.view()['state']['questions']], ['Which currency?', 'Asked on the timeline before?'])
        self.assertEqual(self.count('timeline_questions'), 1)
        self.assertNotEqual(unlinked['id'], first['id'])

    def test_a_new_question_is_never_filed_on_the_timeline(self):
        result = self.file([{'action': 'ask', 'text': 'Which month?', 'blocking': True}])
        self.assertEqual((result.status, result.error['code']), ('error', 'validation_error'), result.to_dict())
        self.assertIn('signoffs_input_create', self.registry.get('timeline_file').description)

    def test_the_owner_answer_is_filed_at_once_with_their_words_and_only_once(self):
        asked = self.ask('Which currency?')
        self.respond(asked, selected_choices=['usd'], notes='Dollars, for everyone.')
        result = self.file_answer(asked, 'Pay every creator in dollars.')
        self.assertEqual(result.status, 'ok', result.to_dict())
        rows = self.rows('SELECT kind,text,created_by,sources_json FROM timeline_entries')
        self.assertEqual([row[:3] for row in rows], [('decision', 'Pay every creator in dollars.', self.lead)])
        sources = json.loads(rows[0][3])
        self.assertEqual(sources[0]['ref'], 'signoff:' + asked['id'])
        self.assertIn('Dollars, for everyone.', sources[0]['quote'])
        self.assertEqual(self.count('signoffs'), 1)
        again = self.file_answer(asked, 'Again.')
        self.assertEqual((again.status, again.error['code']), ('error', 'validation_error'), again.to_dict())
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.registry.get('timeline_file_answer').default_mode, 'allow')

    def test_an_answer_to_a_question_asked_about_no_task_or_project_needs_an_item_since_global_has_no_timeline(self):
        asked = self.ask('Global rule?', source=False)
        self.respond(asked, selected_choices=['usd'])
        result = self.file_answer(asked, 'Pay in dollars.')
        self.assertEqual((result.status, result.error['code'], result.error['message']),
                         ('error', 'validation_error', NO_GLOBAL_ANSWER), result.to_dict())
        result = self.file_answer(asked, 'Pay in dollars.', item={'type': 'global', 'id': 'global', 'project_id': None})
        self.assertEqual((result.status, result.error['code'], result.error['message']),
                         ('error', 'validation_error', NO_GLOBAL), result.to_dict())
        self.assertEqual(self.count(), 0)
        # Naming a Task with item still files it, and the answer is then used up.
        filed = self.file_answer(asked, 'Pay in dollars.', item=self.item)
        self.assertEqual(filed.status, 'ok', filed.to_dict())
        self.assertEqual(self.rows('SELECT kind,item_type,item_id FROM timeline_entries'), [('decision', 'task', self.item['id'])])

    def test_a_filing_on_global_is_refused_for_the_coordinator_and_held_nothing(self):
        item = {'type': 'global', 'id': 'global', 'project_id': None}
        result = self.app.invoke(self.ctx(self.lead), 'timeline_file', {'scope': 'global', 'item': item,
                                 'changes': [{'action': 'add', 'kind': 'fact', 'text': 'x'}]}, {'idempotency_key': str(uuid4())})
        self.assertEqual((result.status, result.error['code'], result.error['message']), ('error', 'validation_error', NO_GLOBAL))
        self.assertEqual((self.count(), self.count('signoffs')), (0, 0))

    def test_only_an_answered_owner_question_of_the_caller_is_filed(self):
        pending = self.ask('Which currency?')
        self.assertEqual(self.file_answer(pending).error['code'], 'validation_error')
        self.assertEqual(self.file_answer({'id': str(uuid4())}).error['code'], 'not_found')
        self.respond(pending, selected_choices=['local'])
        self.assertIn(self.file_answer(pending, who=self.worker).error['code'], ('forbidden', 'not_found'))
        self.assertEqual(self.file_answer(pending, kind='goal').error['code'], 'validation_error')
        self.assertEqual(self.count(), 0)
        filed = self.file_answer(pending, 'Pay in local currency.', kind='fact')
        self.assertEqual(filed.status, 'ok', filed.to_dict())
        self.assertEqual(self.rows('SELECT kind,item_id FROM timeline_entries'), [('fact', self.item['id'])])

    def test_answer_accepts_a_question_id_prefix_and_keeps_state_checks(self):
        pending = self.ask('Which currency?')
        abbreviated = {'id': pending['id'][:8]}
        refused = self.file_answer(abbreviated)
        self.assertEqual((refused.error['code'], refused.error['message']),
                         ('validation_error', 'The owner has not answered this question'))
        self.respond(pending, selected_choices=['usd'])
        filed = self.file_answer(abbreviated, 'Pay in dollars.')
        self.assertEqual(filed.status, 'ok', filed.to_dict())
        self.assertEqual(self.rows('SELECT kind,item_id FROM timeline_entries'), [('decision', self.item['id'])])

    def test_the_answer_asks_for_the_stale_check_only_when_it_is_a_decision(self):
        decision = self.ask('Which currency?')
        self.respond(decision, selected_choices=['usd'])
        filed = self.file_answer(decision, 'Pay every creator in dollars.')
        self.assertEqual(filed.status, 'ok', filed.to_dict())
        self.assertEqual(plain(filed.data)['check_stale'],
                         'You recorded a decision on Task "Pay creators". Check now whether this Task or any open subtask '
                         'below it is stale under it: no longer needed, or going against it. Close or change those. Open '
                         'subtasks below it now: 0.')
        fact = self.ask('Which bank?')
        self.respond(fact, selected_choices=['usd'])
        told = self.file_answer(fact, 'Pay from the dollar account.', kind='fact')
        self.assertEqual(told.status, 'ok', told.to_dict())
        self.assertNotIn('check_stale', plain(told.data))


if __name__ == '__main__':
    unittest.main()
