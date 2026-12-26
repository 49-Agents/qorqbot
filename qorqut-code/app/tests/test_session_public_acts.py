"""A session does something public in the owner's name only on a yes of the owner that still holds."""
from dataclasses import replace
import json
import unittest

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, new_id, plain

from qorqut.domains.timeline import Timeline
from qorqut.sessions import public_acts

import private_thread_runtime as threads
from test_sessions_core import SessionCase

ACT = 'Publish the launch post on the example forum from the product account on Friday at 9:00.'
YES_NO = [{'id': 'post', 'label': 'Post it', 'explanation': 'It is published.'},
          {'id': 'hold', 'label': 'Not yet', 'explanation': 'Nothing is published.'}]


class PublicActCase(SessionCase):
    def setUp(self):
        super().setUp()
        self.sessions.booted = True
        self.runtime.timeline = Timeline(self.runtime)

    def card(self, form, **answer):
        card = self.ok('signoffs_input_create', {'request_key': new_id(), 'form': {'explanation': 'Read it.', **form}},
                       ctx=self.manager)['signoff']
        if answer:
            result = self.runtime.signoffs.respond(
                self.runtime.owner, card['id'], proposal_revision=card['proposal_revision'], payload_hash=card['payload_hash'],
                expected_status_revision=card['status_revision'], idempotency_key=new_id(), **answer)
            self.assertEqual(result.status, 'ok', result.error and plain(result.error))
        return card['id']

    def yes(self, **changes):
        form = {'kind': 'question', 'title': 'Publish the launch post?', 'selection_mode': 'single', 'choices': YES_NO}
        return self.card(form, **{'selected_choices': ['post'], **changes})

    def args(self, **approval):
        return {'title': 'Post the launch', 'brief': 'Post it.', 'public_act': {'what': ACT, 'approval': approval}}

    def refusal(self, says, **approval):
        self.refused('sessions_start', self.args(**approval), ctx=self.manager, code='not_approved', says=says)

    def started(self, **approval):
        identity = self.ok('sessions_start', self.args(**approval), ctx=self.manager)['session']['id']
        self.tickle()
        return identity

    def ctx_of(self, identity):
        with self.runtime.database.read() as uow:
            revision = uow.repository('agent_profiles').get(identity)['revision']
        return replace(super().ctx_of(identity), profile_revision=revision)

    def check(self, identity):
        return self.ok('public_act_check', {}, ctx=self.ctx_of(identity))

    def act(self, identity):
        with self.runtime.database.read() as uow:
            return public_acts.load(uow.connection, identity)


class CardTests(PublicActCase):
    def test_a_launch_question_the_owner_skipped_starts_nothing_in_their_name(self):
        question = lambda key, prompt: {'id': key, 'prompt': prompt, 'selection_mode': 'single',
                                        'choices': YES_NO}
        card = self.card({'schema_version': 2, 'kind': 'question', 'title': 'Two things',
                          'questions': [question('price', 'Keep the price?'), question('launch', 'Launch on Friday?')]},
                         answers=[{'question_id': 'price', 'selected_choices': ['post'], 'notes': ''},
                                  {'question_id': 'launch', 'selected_choices': [], 'notes': '', 'not_now': True}])
        self.refusal('several questions', signoff_id=card)
        self.refusal('not now', signoff_id=card, question='launch')
        self.assertEqual(self.ok('sessions_list', ctx=self.manager)['sessions'], [])
        self.ok('sessions_start', self.args(signoff_id=card, question='price'), ctx=self.manager)

    def test_a_card_that_waits_or_holds_no_yes_is_refused_with_its_reason(self):
        self.refusal('still waits', signoff_id=self.card({'kind': 'question', 'title': 'Publish?', 'selection_mode': 'single',
                                                          'choices': YES_NO}))
        seen = self.card({'kind': 'acknowledge', 'title': 'The post goes out', 'selection_mode': 'none'}, notes='')
        self.refusal('approves nothing', signoff_id=seen)
        card = self.yes()
        self.refusal('not in the owner', signoff_id=card, quote='publish it tonight')

    def test_an_approved_draft_is_a_yes_to_the_text_as_the_owner_left_it_and_a_rejected_one_is_none(self):
        fields = [{'id': 'body', 'label': 'Post', 'value': 'We are live.', 'multiline': True}]

        def draft(note, answer='approve'):
            return self.card({'kind': 'draft_review', 'title': 'Launch post', 'selection_mode': 'none', 'draft_fields': fields},
                             notes=note, draft_values={'body': 'We are live today.'}, draft_answer=answer)
        identity = self.started(signoff_id=draft('Only on LinkedIn.'))
        self.assertIn('Approved text:\nPost: We are live today.\nNote: Only on LinkedIn.', self.chat.opened[-1]['text'])
        self.assertTrue(self.check(identity)['holds'])
        self.refusal('the owner rejected the draft', signoff_id=draft('Post it now', 'reject'), quote='Post it now')

        def returned(note, quote=None):         # a draft answered before it had Approve and Reject
            return public_acts.PublicActs._draft({'draft_fields': fields}, {'draft_values': {'body': 'We are live today.'}}, note, quote)[0]
        self.assertEqual(returned(''), 'Post: We are live today.')
        with self.assertRaisesRegex(DomainError, 'with a note: "Shorter, and do not post yet."'):
            returned('Shorter, and do not post yet.')
        self.assertIn('Note: Good. Post it now.', returned('Good. Post it now.', 'post it now'))


class SessionTests(PublicActCase):
    def test_a_session_is_told_what_it_may_do_and_one_given_nothing_only_prepares(self):
        plain_one = self.start()['id']
        self.tickle()
        self.assertIn(public_acts.NONE, self.chat.opened[-1]['text'])
        self.assertFalse(self.check(plain_one)['holds'])

        identity = self.started(signoff_id=self.yes())
        said = self.chat.opened[-1]['text']
        for part in (ACT, 'Approved by card ', 'Publish the launch post?\nAnswer: Post it', 'public_act_check'):
            self.assertIn(part, said)
        self.assertNotIn(public_acts.NONE, said)
        self.assertIsNone(self.act(identity)['checked_at'])
        answer = self.check(identity)
        self.assertEqual((answer['holds'], answer['what']), (True, ACT))
        self.assertIsNotNone(self.act(identity)['checked_at'])

    def test_a_message_keeps_the_permission_and_only_a_new_one_replaces_it(self):
        identity = self.started(signoff_id=self.yes())
        self.ok('sessions_send', {'session_id': identity, 'text': 'Use the short title.'}, ctx=self.manager)
        self.assertIn('unchanged: ' + ACT, self.chat.sent[-1][1])
        other = 'Publish the reply under the launch post today.'
        self.ok('sessions_send', {'session_id': identity, 'text': 'Now the reply.', 'public_act': {
            'what': other, 'approval': {'signoff_id': self.yes()}}}, ctx=self.manager)
        self.assertIn(other, self.chat.sent[-1][1])
        self.assertEqual(self.check(identity)['what'], other)
        prepared = self.start()['id']
        self.tickle()
        self.ok('sessions_send', {'session_id': prepared, 'text': 'Go on.'}, ctx=self.manager)
        self.assertIn(public_acts.NONE, self.chat.sent[-1][1])


class OtherApprovalTests(PublicActCase):
    def test_a_standing_decision_holds_until_it_is_removed(self):
        task = threads.report_task(self.runtime)

        def entry(action, **values):
            identity = new_id()
            with self.runtime.database.transaction() as uow:
                threads.fill_row(uow.connection, 'timeline_entries', {
                    'id': identity, 'item_type': 'task', 'item_id': task['id'], 'project_id': None, 'action': action,
                    'sources_json': '[]', 'refs_json': '[]', 'created_at': '2026-11-20T10:00:00.000000Z',
                    'created_by': self.manager.principal_id, **values})
            return identity
        decision = entry('add', sequence=1, kind='decision', text='Replies to comments are posted without asking.')
        identity = self.started(entry_id=decision)
        self.assertTrue(self.check(identity)['holds'])
        entry('remove', sequence=2, removes_id=decision)
        answer = self.check(identity)
        self.assertEqual((answer['holds'], answer['reason']), (False, 'the decision no longer stands'))
        self.refusal('no longer stands', entry_id=decision)

    def test_a_message_is_not_a_yes_also_one_kept_by_an_earlier_version(self):
        thread = threads.create(self.runtime, 'Yes, publish the launch post on Friday.')
        self.refused('sessions_start', self.args(message_id=f'thread:{thread}'), ctx=self.manager)
        identity = self.started(signoff_id=self.yes())
        with self.runtime.database.transaction() as uow:
            uow.connection.execute('UPDATE session_public_acts SET approval_json=? WHERE session_id=?',
                                   (json.dumps({'message_id': f'thread:{thread}'}), identity))
        answer = self.check(identity)
        self.assertEqual((answer['holds'], answer['reason']), (False, "a message is not the owner's yes; ask with a card"))

    def test_a_preference_holds_while_its_sentence_stands(self):
        kept = {'text': '- You may post replies to comments without asking.'}
        self.runtime.application.registry.register(OperationDescriptor(
            'preferences_list', schema({'scope': {'type': 'string'}, 'target': {'type': 'string'}}), effect_kind='read',
            scope_kinds=frozenset({'global'}), supports_signoff=False, read=lambda ctx, args, options, uow: dict(kept)))
        self.refused('sessions_start', self.args(preference='all'), ctx=self.manager, says='quote')
        identity = self.started(preference='all', quote='You may post replies to comments without asking.')
        self.assertTrue(self.check(identity)['holds'])
        kept['text'] = '- Ask before every reply.'
        self.assertFalse(self.check(identity)['holds'])


class ScheduleTests(PublicActCase):
    def run_of(self, public_act, card):
        """A run of a saved schedule; ``card`` is the Signoff the owner saved it with, if any."""
        schedule, stamp = new_id(), '2026-11-22T00:00:00.000000Z'
        with self.runtime.database.transaction() as uow:
            uow.repository('schedules', project_id=None).insert({
                'id': schedule, 'scope': 'global', 'project_id': None, 'name': 'weekly', 'created_by': self.owner,
                'created_at': stamp, 'updated_by': self.owner, 'updated_at': stamp, 'when_json': {'kind': 'daily'},
                'occurrence_count': 0, 'next_at': None, 'last_slot': None, 'action_kind': 'session',
                'action_ref_json': {'title': 'Weekly', 'brief': 'Post it.', 'public_act': public_act}, 'status': 'active',
                'paused_reason': None, 'paused_by': None, 'legacy_ref': None,
                'approval_json': card and {'signoff_id': card, 'approved_at': stamp, 'approved_by': self.owner}})
            found = uow.repository('schedules', project_id=None).get(schedule)
            identity = self.sessions.start_scheduled(uow, found)
        self.tickle()
        return schedule, identity

    def approved(self):
        return threads.card(self.runtime, {}, at='2026-11-21T00:00:00.000000Z', operation='schedules_session_set',
                            decision_json='{"kind":"approve","by":"%s","at":"2026-11-21T00:00:00.000000Z"}' % self.owner)

    def test_a_run_stands_on_its_schedules_card_until_the_schedule_is_removed(self):
        schedule, identity = self.run_of({'what': ACT}, self.approved())
        self.assertIn("Approved by this schedule's approved card", self.chat.opened[-1]['text'])
        self.assertTrue(self.check(identity)['holds'])
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE schedules SET status='ended',updated_at='2026-11-23T00:00:00.000000Z' WHERE id=?",
                                   (schedule,))
        self.assertEqual(self.check(identity)['reason'], 'the schedule was removed')

    def test_a_schedule_saved_without_a_card_or_an_approval_only_prepares(self):
        _, identity = self.run_of({'what': ACT}, None)
        self.assertIn(public_acts.NONE, self.chat.opened[-1]['text'])
        self.assertFalse(self.check(identity)['holds'])


if __name__ == '__main__':
    unittest.main()
