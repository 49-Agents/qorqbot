"""How long an approval card stays valid: what may change while it waits, and what happens when it cannot work any more."""
import json
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError, PolicyDecision, new_id, plain
import test_signoff_submissions as fixture


class CardValidityTests(unittest.TestCase):
    agent = fixture.SubmissionTests.agent
    coordinator = fixture.SubmissionTests.coordinator
    ok = fixture.SubmissionTests.ok

    def setUp(self):
        fixture.SubmissionTests.setUp(self)
        self.task = self.ok(self.call('tasks_create', title='Before'))['task']['id']

    def call(self, name, **args):
        return self.app.invoke(self.worker, name, {'scope': 'global', **args}, {'idempotency_key': new_id()})

    def update(self, **changes):
        return self.call('tasks_update', task_id=self.task, changes=changes)

    def card(self, **changes):
        """A card for this change of the Task; every other call stays allowed."""
        self.policy.modes['tasks_update'] = 'signoff'
        raised = self.update(**changes)
        self.policy.modes.pop('tasks_update')
        self.assertEqual(raised.status, 'signoff_required', raised.error)
        return plain(raised.signoff)

    def approve(self, card, mode='signoff', decision='approve', feedback=None):
        self.policy.modes['tasks_update'] = mode
        result = self.signoffs.review(self.ctx, card['id'], decision=decision, proposal_revision=card['proposal_revision'],
                                      payload_hash=card['payload_hash'], expected_status_revision=card['status_revision'],
                                      idempotency_key=new_id(), feedback=feedback)
        self.signoffs.run_one(card['id'])
        self.policy.modes.pop('tasks_update')
        return result

    def stored(self, card):
        with self.db.read() as uow:
            state, error = uow.connection.execute('SELECT state,error_json FROM signoffs WHERE id=?', (card['id'],)).fetchone()
            events = uow.connection.execute("SELECT summary FROM inbox_events WHERE source_id=? AND event_type='action_outcome'",
                                            (card['id'],)).fetchall()
        return state, (json.loads(error) if error else {}).get('message'), [row[0] for row in events]

    def test_a_comment_and_another_field_leave_the_card_valid_and_are_kept(self):
        card = self.card(title='After', next_step='Call them')
        self.ok(self.call('tasks_comment', task_id=self.task, text='A note'))
        changed = self.update(status_line='Waiting for the invoice')
        self.assertEqual((changed.status, changed.warnings), ('ok', ()))
        self.assertEqual(self.approve(card).status, 'accepted')
        self.assertEqual(self.stored(card)[0], 'applied')
        task = self.ok(self.call('tasks_get', task_id=self.task))['task']
        self.assertEqual((task['title'], task['next_step'], task['status_line']),
                         ('After', 'Call them', 'Waiting for the invoice'))

    def test_a_change_of_what_the_card_writes_names_the_card_and_tells_the_proposer_once(self):
        for field in ('title', 'next_step'):
            card = self.card(**{field: 'After'})
            other = self.card(status_line='Not concerned')
            changed = self.update(**{field: 'Something else'})
            self.assertEqual(changed.status, 'ok', changed.error)
            warning, = changed.warnings
            self.assertIn(field, warning)
            self.assertIn('Raise it again', warning)
            state, message, events = self.stored(card)
            self.assertEqual((state, len(events)), ('conflicted', 1))
            self.assertIn(field, message)
            self.assertEqual(self.stored(other)[0], 'pending')
            self.assertEqual(self.approve(card).status, 'error')
            self.assertEqual(self.ok(self.call('tasks_get', task_id=self.task))['task'][field], 'Something else')

    def test_what_the_owner_writes_on_a_card_outdated_meanwhile_is_kept_and_nothing_is_carried_out(self):
        for decision, status, state in (('approve', 'error', 'conflicted'), ('reject', 'ok', 'rejected')):
            card = self.card(title='After')
            self.ok(self.update(title='Changed before ' + decision))
            result = self.approve(card, decision=decision, feedback='Also call them')
            self.assertEqual((result.status, self.stored(card)[0]), (status, state), result.error)
            with self.db.read() as uow:
                saved, = uow.connection.execute('SELECT payload_json FROM signoff_submissions WHERE signoff_id=?',
                                                (card['id'],)).fetchall()
            self.assertEqual(json.loads(saved[0]), {'decision': decision, 'feedback': 'Also call them'})
            self.assertEqual(self.ok(self.call('tasks_get', task_id=self.task))['task']['title'], 'Changed before ' + decision)

    def test_a_relaxed_rule_leaves_the_card_valid_and_a_forbidden_one_voids_it(self):
        card = self.card(title='Allowed by now')
        self.assertEqual(self.approve(card, mode='allow').status, 'accepted')
        self.assertEqual(self.stored(card)[0], 'applied')
        card = self.card(title='Forbidden by now')
        self.policy.modes['tasks_update'] = 'signoff'
        self.signoffs.void_outdated()
        self.assertEqual(self.stored(card)[0], 'pending')
        self.policy.modes['tasks_update'] = 'deny'
        self.signoffs.void_outdated()
        state, message, events = self.stored(card)
        self.assertEqual((state, len(events)), ('conflicted', 1), message)

    def test_a_card_whose_extension_is_missing_for_a_while_goes_on_waiting_and_works_when_it_is_back(self):
        off = mock.patch.object(self.policy, 'resolve', lambda *args: PolicyDecision('deny', 'not_in_effect'))
        gone = mock.patch.dict(self.app.registry._descriptors)
        for name, missing in (('switched off', off), ('not loaded', gone)):
            with self.subTest(name):
                card = self.card(title='After: ' + name)
                with missing:
                    if missing is gone:
                        del self.app.registry._descriptors['tasks_update']
                    with self.db.read() as uow, self.assertRaises(DomainError):
                        self.signoffs._validate(self.signoffs._waiting(uow)[0], uow)
                    self.signoffs.void_outdated()
                self.assertEqual(self.stored(card), ('pending', None, []))
                self.assertEqual(self.approve(card).status, 'accepted')
                self.assertEqual(self.stored(card)[0], 'applied')


if __name__ == '__main__':
    unittest.main()
