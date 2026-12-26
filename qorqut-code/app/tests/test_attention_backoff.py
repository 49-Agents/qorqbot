"""Board reminders retain their three and thirty minute clocks and the owner message buffer."""
from datetime import datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from qorqut.agents.attention_delivery import _backoff
from qorqut_agentic.behavior.attention_clock import advance

START = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
at = lambda minutes: (START + timedelta(minutes=minutes)).isoformat(timespec='microseconds').replace('+00:00', 'Z')


class ClockBackoffTests(unittest.TestCase):
    def setUp(self):
        self.state = {'board_mode': 'normal', 'focus_generation': 1}

    def step(self, minutes, *, event=None, mode='normal', backoff=None):
        state = dict(self.state)
        if event == 'delivered':
            state['delivered_kind'] = 'board_' + mode
        result = advance(state, now=at(minutes), mode=mode, focus_generation=1, event=event, backoff=backoff)
        self.state = {key: result[key] for key in ('board_mode', 'board_due_at', 'last_agent_activity_at',
                                                    'last_owner_message_at', 'focus_generation', 'reminder_sequence')}
        return result['due_at']

    def test_normal_and_reassess_board_starts_remain_three_and_thirty_minutes(self):
        self.assertEqual(self.step(0), at(3))
        self.assertEqual(self.step(0, mode='reassess'), at(30))

    def test_owner_message_buffer_extends_both_board_modes(self):
        self.assertEqual(self.step(0, event='owner_message', mode='normal'), at(15))
        self.assertEqual(self.step(0, event='owner_message', mode='reassess'), at(30))
        self.assertEqual(self.state['last_owner_message_at'], at(0))

    def test_activity_and_new_events_adjust_the_normal_board_deadline(self):
        self.assertEqual(self.step(0), at(3))
        self.assertEqual(self.step(2, event='agent_activity'), at(5))
        self.state['board_due_at'] = at(30)
        fresh = {'previous_delivery_at': at(0), 'changed_at': at(10)}
        self.assertEqual(self.step(11, backoff=fresh), at(13))

    def test_delivered_board_reminder_does_not_rearm_in_the_delivery_event(self):
        self.assertEqual(self.step(0), at(3))
        self.assertIsNone(self.step(3, event='delivered'))

    def test_empty_board_does_not_arm_a_reminder(self):
        self.assertIsNone(self.step(0, mode='empty'))


class BackoffInputTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.executescript('''
            CREATE TABLE attention_reminders (agent_id TEXT, kind TEXT, state TEXT, delivered_at TEXT);
            CREATE TABLE inbox_events (id INTEGER PRIMARY KEY, actor_id TEXT, created_at TEXT);
            CREATE TABLE inbox_deliveries (agent_id TEXT, event_id INTEGER, required INTEGER);''')
        self.uow = NS(connection=self.conn)
        patch('qorqut.management.identity.configured_ordubashy', return_value='coordinator').start()
        self.addCleanup(patch.stopall)
        self.conn.execute("INSERT INTO attention_reminders VALUES('coordinator','board_normal','submitted',?)", (at(60),))
        self.conn.execute("INSERT INTO attention_reminders VALUES('coordinator','board_reassess','cancelled',?)", (at(90),))
        # A retained legacy Focus delivery is inert for the current board clock.
        self.conn.execute("INSERT INTO attention_reminders VALUES('coordinator','focus','submitted',?)", (at(100),))
        self.state = {'last_owner_message_at': at(10), 'last_agent_activity_at': at(61)}

    def read(self, event=None, moment=120, agent='coordinator'):
        return _backoff(self.uow, agent, self.state, event, at(moment))

    def test_a_worker_backs_off_on_its_own_reminders_and_inbox(self):
        self.conn.execute("INSERT INTO attention_reminders VALUES('worker','board_reassess','submitted',?)", (at(70),))
        self.conn.execute("INSERT INTO inbox_events VALUES(7,'coordinator',?)", (at(85),))
        self.conn.execute("INSERT INTO inbox_events VALUES(8,'other',?)", (at(99),))
        self.conn.executemany("INSERT INTO inbox_deliveries VALUES('worker',?,?)", ((7, 1), (8, 0)))
        self.state = {}
        self.assertEqual(self.read(agent='worker'), {'previous_delivery_at': at(70), 'changed_at': at(85)})

    def test_a_short_reply_to_a_reminder_is_not_a_change_but_later_work_is(self):
        self.assertEqual(self.read(), {'previous_delivery_at': at(60), 'changed_at': at(10)})
        self.state['last_agent_activity_at'] = at(64)
        self.assertEqual(self.read()['changed_at'], at(64))
        self.assertEqual(self.read('agent_activity', 100)['changed_at'], at(100))

    def test_an_owner_message_and_someone_elses_inbox_event_are_changes(self):
        self.assertEqual(self.read('owner_message', 110)['changed_at'], at(110))
        self.conn.execute("INSERT INTO inbox_events VALUES(1,'worker',?)", (at(80),))
        self.conn.execute("INSERT INTO inbox_events VALUES(2,'coordinator',?)", (at(95),))
        self.conn.execute("INSERT INTO inbox_events VALUES(3,'worker',?)", (at(99),))
        self.conn.executemany("INSERT INTO inbox_deliveries VALUES('coordinator',?,?)", ((1, 1), (2, 1), (3, 0)))
        self.assertEqual(self.read()['changed_at'], at(80))

    def test_the_reminder_being_delivered_is_not_its_own_predecessor(self):
        self.assertIsNone(self.read('delivered', 60)['previous_delivery_at'])


if __name__ == '__main__':
    unittest.main()
