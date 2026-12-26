"""Switching a card's notification on sends one message; a card that waits long is in the daily summary by itself."""
import json
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, new_id, plain

import test_signoff_acknowledge as fixture

BEFORE = '2026-11-12T11:00:00.000000Z'     # 06:00 in New York, before the daily summary hour
MORNING = '2026-11-12T15:00:00.000000Z'    # 10:00 in New York
SOON = '2026-11-12T15:00:30.000000Z'
HOUR_LATER = '2026-11-12T16:00:31.000000Z'
NEXT_DAY = '2026-11-13T15:00:00.000000Z'
QUESTION = {'title': 'Choose a date', 'kind': 'question', 'explanation': 'Which date?', 'selection_mode': 'none'}


class NotifyTests(unittest.TestCase):
    setUp = fixture.AcknowledgeTests.setUp
    invoke = fixture.AcknowledgeTests.invoke
    task = fixture.AcknowledgeTests.task
    agent = fixture.AcknowledgeTests.agent
    coordinator = fixture.AcknowledgeTests.coordinator
    post = fixture.AcknowledgeTests.post

    def ask(self, ctx, key='date', **attention):
        result = self.post(ctx, key=key, form=QUESTION, **({'attention': attention} if attention else {}))
        self.assertEqual(result.status, 'ok', result.error)
        data = plain(result.data)
        return data['signoff']['id'], data['notification']

    def switch(self, ctx, identity, **attention):
        result = self.app.invoke(ctx, 'signoffs_attention_set', {'scope': 'global', 'signoff_id': identity,
            'attention': attention}, {'idempotency_key': new_id()})
        self.assertEqual(result.status, 'ok', result.error)
        return plain(result.data)['notification']

    def tick(self, moment):
        self.signoffs.clock = lambda: moment
        self.signoffs.notifications.tick()

    def sent(self):
        """Every delivery ever made, oldest first: its kind and its cards."""
        with self.db.read() as uow:
            return [(row[0], sorted(json.loads(row[1]))) for row in uow.connection.execute(
                'SELECT kind, signoff_ids_json FROM signoff_notifications ORDER BY created_at, rowid')]

    def shown(self):
        return [(item['kind'], sorted(row['id'] for row in item['items']))
                for item in self.signoffs.notifications.deliveries(self.ctx)['items']]

    def test_switching_it_on_sends_one_message_and_then_only_the_summary_lists_it(self):
        self.signoffs.clock = lambda: BEFORE
        ctx = self.coordinator()
        card, said = self.ask(ctx)
        self.assertIn('No message is sent', said)
        self.tick(BEFORE)
        self.assertEqual(self.sent(), [])
        said = self.switch(ctx, card, notify=True)
        self.assertIn('One message goes to the owner within a minute', said)
        self.assertIn('daily summary (08:00 America/New_York)', said)
        for _ in range(3):
            self.tick(BEFORE)
        self.assertEqual(self.sent(), [('individual', [card])])
        # Another reason is not another message.
        self.assertIn('already had the message', self.switch(ctx, card, notify=True, reason='The venue asks'))
        self.tick(MORNING)
        self.tick(HOUR_LATER)
        self.assertEqual(self.sent(), [('individual', [card]), ('summary', [card])])
        self.assertEqual(self.shown(), [('summary', [card])])    # the summary takes the place of the older message

    def test_an_urgent_card_keeps_its_hourly_reminder_until_it_is_no_longer_urgent(self):
        self.signoffs.clock = lambda: MORNING
        ctx = self.coordinator()
        card, said = self.ask(ctx, notify=True)
        self.tick(MORNING)
        self.signoffs.clock = lambda: SOON
        said = self.switch(ctx, card, notify=True, urgent=True, reason='The flight leaves today')
        self.assertIn('within a minute, then one every hour', said)
        self.tick(SOON)
        self.tick(HOUR_LATER)
        self.assertEqual(self.sent(), [('individual', [card])] * 3)
        self.assertIn('already had the message', self.switch(ctx, card, notify=True))
        self.tick('2026-11-12T17:30:00.000000Z')
        self.assertEqual(len(self.sent()), 3)

    def test_a_snoozed_card_is_told_once_more_when_the_snooze_ends(self):
        self.signoffs.clock = lambda: MORNING
        ctx = self.coordinator()
        card, _ = self.ask(ctx, notify=True)
        self.tick(MORNING)
        self.signoffs.notifications.snooze(self.ctx, card, HOUR_LATER)
        self.assertIn("when the owner's snooze ends", self.switch(ctx, card, notify=True, reason='The venue asks'))
        self.tick('2026-11-12T15:30:00.000000Z')
        self.assertEqual(self.shown(), [])
        self.tick(HOUR_LATER)
        self.tick(HOUR_LATER)
        self.assertEqual(self.sent(), [('individual', [card])] * 2)

    def test_a_card_without_a_notification_can_wait_and_only_its_owner_puts_it_off(self):
        self.signoffs.clock = lambda: MORNING
        ctx = self.coordinator()
        card, _ = self.ask(ctx)
        with self.assertRaises(DomainError) as refused:
            self.signoffs.notifications.snooze(ctx, card, HOUR_LATER)
        self.assertEqual(refused.exception.code, 'forbidden')
        self.signoffs.notifications.snooze(self.ctx, card, HOUR_LATER)
        with self.db.read() as uow:
            row = uow.connection.execute('SELECT notify,snoozed_until FROM signoff_attention WHERE signoff_id=?', (card,)).fetchone()
        self.assertEqual(tuple(row), (0, HOUR_LATER))
        self.tick(HOUR_LATER)
        self.assertEqual(self.sent(), [])

    def test_a_card_that_waits_long_is_in_the_summary_though_nobody_switched_it_on(self):
        self.signoffs.clock = lambda: BEFORE
        ctx = self.coordinator()
        old, _ = self.ask(ctx, key='old')
        self.tick(MORNING)
        self.assertEqual(self.sent(), [])                        # not a day yet
        self.signoffs.clock = lambda: NEXT_DAY
        self.ask(ctx, key='new')
        self.tick(NEXT_DAY)
        self.tick(NEXT_DAY)
        self.assertEqual(self.sent(), [('summary', [old])])
        self.assertEqual(self.shown(), [('summary', [old])])


if __name__ == '__main__':
    unittest.main()
