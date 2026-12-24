"""``request_user_input`` with Signoffs: each card's state at the moment of the call, and one already decided is not asked again."""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, new_id, plain

import test_signoff_acknowledge as fixture
from qorqut.native_chat.user_input import NEXT, UserInput

CHOICES = [{'id': 'fri', 'label': 'Friday', 'explanation': 'The hall is free'}, {'id': 'sat', 'label': 'Saturday', 'explanation': 'Costs more'}]
QUESTION = {'title': 'Choose a date', 'kind': 'question', 'explanation': 'Which date?', 'selection_mode': 'single', 'choices': CHOICES}


class CardStateTests(unittest.TestCase):
    invoke = fixture.AcknowledgeTests.invoke
    agent = fixture.AcknowledgeTests.agent
    coordinator = fixture.AcknowledgeTests.coordinator
    post = fixture.AcknowledgeTests.post
    respond = fixture.AcknowledgeTests.respond

    def setUp(self):
        fixture.AcknowledgeTests.setUp(self)
        self.caller = self.coordinator()
        self.input = UserInput(NS(application=NS(signoffs=self.signoffs)))
        # Who may read a record is the resolver's own rule, with its own tests.
        for name, value in (('caller', lambda _self, ctx, uow: ctx), ('resolve', lambda _self, ctx, reference, uow, **_: {})):
            patcher = patch.object(UserInput, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ask(self, key):
        result = self.post(self.caller, key=key, form=QUESTION)
        self.assertEqual(result.status, 'ok', result.error)
        return plain(result.data)['signoff']

    def show(self, *references):
        with self.db.read() as uow:
            return self.input.read(self.caller, {'message': 'Please decide.', 'references': [
                {'type': kind, 'id': identity} for kind, identity in references]}, {}, uow)

    def test_a_decided_card_is_not_offered_and_the_answer_says_what_the_owner_decided(self):
        decided, waiting = self.ask('one'), self.ask('two')
        shown = self.show(('signoff', decided['id']), ('signoff', waiting['id']))
        self.assertEqual([(card['state'], card['shown']) for card in shown['cards']], [('pending', True)] * 2)
        self.assertEqual(shown['next'], NEXT)
        self.assertEqual(self.respond(decided, selected_choices=['fri'], notes='Before noon').status, 'ok')
        shown = self.show(('signoff', decided['id']), ('signoff', waiting['id']))
        self.assertEqual([item['id'] for item in shown['user_input']['references']], [waiting['id']])
        first, second = shown['cards']
        self.assertEqual((first['id'], first['shown'], first['state'], first['owner_said']),
                         (decided['id'], False, 'answered', 'Friday: Before noon'))
        self.assertTrue(first['decided_at'])
        self.assertEqual((second['id'], second['shown']), (waiting['id'], True))
        self.assertIn('already decided', shown['next'])

    def test_nothing_is_shown_when_nothing_is_left_to_ask(self):
        card = self.ask('one')
        withdrawn = self.app.invoke(self.caller, 'signoffs_input_cancel', {'scope': 'global', 'signoff_id': card['id']},
                                    {'idempotency_key': new_id()})
        self.assertEqual(withdrawn.status, 'ok', withdrawn.error)
        for references in ([('signoff', card['id'])], [('signoff', card['id']), ('task', 'work')]):    # a Task is only pointed to
            with self.assertRaises(DomainError) as refused:
                self.show(*references)
            self.assertEqual(refused.exception.code, 'invalid_transition')
            self.assertEqual([(found['id'], found['state']) for found in plain(refused.exception.details)['cards']],
                             [(card['id'], 'cancelled')])


if __name__ == '__main__':
    unittest.main()
