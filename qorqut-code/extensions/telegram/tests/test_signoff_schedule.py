"""Telegram says when a pending scheduled Signoff runs, in the owner's zone, and nothing about an ended one."""
import unittest

from qorqut_operations import local_time
from qorqut_operations.signoffs.inputs import validate_form
from qorqut_telegram.signoffs import SignoffBridge


class ScheduledSignoffTelegramTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(local_time.set_agent_timezone, None)
        local_time.set_agent_timezone('Europe/Berlin')
        self.form = validate_form({'kind': 'acknowledge', 'title': 'Send the note', 'selection_mode': 'none',
                                   'explanation': 'The note to send at nine.'})
        self.bridge = object.__new__(SignoffBridge)

    def text(self, state, schedule):
        return self.bridge.render({'category': 'input_request', 'title': self.form['title'], 'input': self.form,
            'preview': {'input': self.form}, 'state': state, 'schedule': schedule}, 'input',
            'https://example.test/signoffs')

    def test_a_pending_scheduled_item_says_when_it_runs_in_the_owner_zone(self):
        text = self.text('pending', {'state': 'waiting', 'at': '2026-12-01T09:00:00.000000Z', 'needs_approval': True})
        self.assertIn('Runs at 2026-12-01 10:00 CET', text)

    def test_an_ended_item_says_nothing_about_its_time(self):
        for state, schedule in (('applied', {'state': 'ran', 'at': '2026-12-01T09:00:00.000000Z'}),
                                ('failed', {'state': 'expired', 'at': '2026-12-01T09:00:00.000000Z'})):
            text = self.text(state, schedule)
            self.assertNotIn('Runs at', text)
            self.assertNotIn('Ran at', text)


if __name__ == '__main__':
    unittest.main()
