"""Characterization of the reminder snooze / dismiss / cancel semantics (``reminders/service.py`` snoozing, fire, dismissal,
cancellation), written BEFORE reminders moved onto the schedules engine. The expected values are what the code did
at that time; the same assertions must hold afterwards, apart from the column names (state -> schedule status)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, new_id

from qorqut.reminders import timing
from qorqut.schedules.engine import ScheduleEngine

from private_thread_runtime import build_runtime

T0 = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)


def at(value):
    return timing.stamp(value)


class SnoozeSemanticsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = build_runtime(Path(directory.name))
        self.addCleanup(self.runtime.database.close)
        self.now = T0
        self.runtime.reminders.clock = lambda: self.now
        self.engine = ScheduleEngine(self.runtime, clock=lambda: self.now, interval=5.0)

    # ----- helpers (the only place that knows how a reminder is stored and called) -----------------------------------------

    def write(self, action):
        with self.runtime.database.transaction() as uow:
            return action(self.runtime.reminders, uow)

    def ok(self, action):
        return self.write(action)

    def refused(self, action):
        with self.assertRaises(DomainError) as caught:
            self.write(action)
        return caught.exception.code

    def create(self, at=None, recurrence=None):
        when = {'kind': 'cron', 'cron': recurrence['schedule'], 'timezone': recurrence['timezone']} if recurrence else {'kind': 'once', 'at': at}
        identity = self.write(lambda service, uow: service.create(uow, self.runtime.owner, {'text': 'Call Nora'}, when))
        self.engine.tick()      # the engine computes the first slot within seconds of a create, as in service
        return identity

    def view(self, identity):
        with self.runtime.database.read() as uow:
            row = self.runtime.reminders.load(uow, identity)
            closes = [r['close_reason'] for r in uow.connection.execute(
                'SELECT close_reason FROM reminder_occurrences WHERE reminder_id=? ORDER BY created_at,id', (identity,))]
        return {'state': row['state'], 'next_at': row['next_at'], 'due_at': row['due_at'],
                'generation': row['generation'], 'open': row['current_occurrence_id'] is not None, 'closes': closes,
                'revision': row['revision'], 'occurrence': row['current_occurrence_id']}

    def pass_at(self, when):
        """The engine claims what is due (two passes: the first one computes a new schedule's first slot), then the reminder pass."""
        self.now = when
        self.engine.tick()
        self.engine.tick()
        with self.runtime.database.transaction() as uow:
            self.runtime.reminders.reconcile(uow)

    def fired(self, identity, when):
        """How many occurrences this pass made for the reminder (the fixture's own agents have daily cleanups too)."""
        def count():
            with self.runtime.database.read() as uow:
                return uow.connection.execute('SELECT count(*) FROM reminder_occurrences WHERE reminder_id=?', (identity,)).fetchone()[0]
        before = count()
        self.pass_at(when)
        return count() - before

    def snooze(self, identity, until):
        return self.ok(lambda service, uow: service.snooze(uow, self.runtime.owner, identity, at(until)))

    def dismiss(self, identity):
        occurrence = self.view(identity)['occurrence']
        return self.ok(lambda service, uow: service.dismiss(uow, self.runtime.owner, identity, occurrence_id=occurrence))

    def cancel(self, identity):
        return self.ok(lambda service, uow: service.cancel(uow, self.runtime.owner, identity))

    # ----- one-off ------------------------------------------------------------------------------------------------------

    def test_a_snoozed_one_off_fires_again_at_the_snooze_time_and_dismiss_finishes_it(self):
        identity = self.create(at=at(T0 + timedelta(minutes=5)))
        first = self.view(identity)
        self.assertEqual((first['state'], first['next_at'], first['generation'], first['open']),
                         ('scheduled', at(T0 + timedelta(minutes=5)), 1, False))
        self.pass_at(T0 + timedelta(minutes=6))
        due = self.view(identity)
        self.assertEqual((due['state'], due['due_at'], due['next_at'], due['open'], due['closes']),
                         ('due', at(T0 + timedelta(minutes=5)), None, True, [None]))
        self.snooze(identity, T0 + timedelta(hours=1))
        snoozed = self.view(identity)
        self.assertEqual((snoozed['state'], snoozed['next_at'], snoozed['generation'], snoozed['open'],
                          snoozed['closes']),
                         ('scheduled', at(T0 + timedelta(hours=1)), 2, False, ['snoozed']))
        self.assertEqual(self.fired(identity, T0 + timedelta(minutes=30)), 0)
        self.assertEqual(self.fired(identity, T0 + timedelta(hours=1, minutes=1)), 1)
        again = self.view(identity)
        self.assertEqual((again['state'], again['due_at'], again['next_at'], again['generation'],
                          again['open'], again['closes']),
                         ('due', at(T0 + timedelta(hours=1)), None, 2, True, ['snoozed', None]))
        self.dismiss(identity)
        done = self.view(identity)
        self.assertEqual((done['state'], done['open'], done['closes']), ('dismissed', False, ['snoozed', 'dismissed']))
        self.assertEqual(self.fired(identity, T0 + timedelta(days=2)), 0)
        self.assertEqual(self.refused(lambda service, uow: service.snooze(uow, self.runtime.owner, identity, at(T0 + timedelta(days=3)))),
                         'invalid_transition')

    def test_a_scheduled_one_off_can_be_snoozed_before_it_is_due(self):
        identity = self.create(at=at(T0 + timedelta(minutes=5)))
        self.snooze(identity, T0 + timedelta(hours=2))
        moved = self.view(identity)
        self.assertEqual((moved['state'], moved['next_at'], moved['generation'], moved['closes']),
                         ('scheduled', at(T0 + timedelta(hours=2)), 2, []))
        self.assertEqual(self.fired(identity, T0 + timedelta(hours=1)), 0)
        self.assertEqual(self.fired(identity, T0 + timedelta(hours=2, seconds=1)), 1)
        self.assertEqual(self.view(identity)['due_at'], at(T0 + timedelta(hours=2)))

    def test_cancel_closes_the_open_occurrence_and_ends_a_one_off_whether_scheduled_or_due(self):
        due, scheduled = self.create(at=at(T0 + timedelta(minutes=5))), self.create(at=at(T0 + timedelta(hours=5)))
        self.pass_at(T0 + timedelta(minutes=6))
        self.cancel(due)
        self.cancel(scheduled)
        self.assertEqual({k: self.view(due)[k] for k in ('state', 'open', 'closes')}, {'state': 'cancelled', 'open': False, 'closes': ['cancelled']})
        self.assertEqual({k: self.view(scheduled)[k] for k in ('state', 'open', 'closes')}, {'state': 'cancelled', 'open': False, 'closes': []})
        self.assertEqual(self.fired(due, T0 + timedelta(days=1)), 0)
        self.assertEqual(self.refused(lambda service, uow: service.cancel(uow, self.runtime.owner, due)), 'invalid_transition')

    def test_a_stale_occurrence_cannot_be_dismissed(self):
        identity = self.create(at=at(T0 + timedelta(minutes=5)))
        self.pass_at(T0 + timedelta(minutes=6))
        self.assertEqual(self.refused(lambda service, uow: service.dismiss(uow, self.runtime.owner, identity, occurrence_id=new_id())),
                         'invalid_transition')

    # ----- recurring ----------------------------------------------------------------------------------------------------

    def recurring(self):
        return self.create(recurrence={'schedule': '0 9 * * *', 'timezone': 'UTC'})

    def test_a_recurring_reminder_keeps_its_next_slot_while_due_and_dismiss_only_clears_the_occurrence(self):
        identity = self.recurring()
        nine = T0 + timedelta(hours=1)
        self.assertEqual(self.view(identity)['next_at'], at(nine))
        self.pass_at(nine + timedelta(minutes=1))
        due = self.view(identity)
        self.assertEqual((due['state'], due['due_at'], due['next_at'], due['open']), ('due', at(nine), at(nine + timedelta(days=1)), True))
        self.dismiss(identity)
        cleared = self.view(identity)
        self.assertEqual((cleared['state'], cleared['next_at'], cleared['open'], cleared['closes']),
                         ('scheduled', at(nine + timedelta(days=1)), False, ['dismissed']))

    def test_snoozing_a_recurring_reminder_replaces_its_next_slot_and_the_cron_resumes_after_the_snoozed_firing(self):
        identity = self.recurring()
        nine = T0 + timedelta(hours=1)
        self.pass_at(nine + timedelta(minutes=1))
        # Snooze to 12:00 the same day: the next slot (tomorrow 09:00) is replaced by 12:00.
        self.snooze(identity, nine + timedelta(hours=3))
        snoozed = self.view(identity)
        self.assertEqual((snoozed['state'], snoozed['next_at'], snoozed['generation'], snoozed['closes']),
                         ('scheduled', at(nine + timedelta(hours=3)), 2, ['snoozed']))
        self.assertEqual(self.fired(identity, nine + timedelta(hours=2)), 0)
        self.assertEqual(self.fired(identity, nine + timedelta(hours=3, minutes=1)), 1)
        again = self.view(identity)
        # Fires at the snooze time (not at the slot), then the calendar resumes with the first slot after now.
        self.assertEqual((again['state'], again['due_at'], again['next_at'], again['generation'], again['closes']),
                         ('due', at(nine + timedelta(hours=3)), at(nine + timedelta(days=1)), 2, ['snoozed', None]))
        self.dismiss(identity)
        self.assertEqual((self.view(identity)['state'], self.view(identity)['next_at']), ('scheduled', at(nine + timedelta(days=1))))
        self.assertEqual(self.fired(identity, nine + timedelta(days=1, minutes=1)), 1)
        self.assertEqual(self.view(identity)['due_at'], at(nine + timedelta(days=1)))

    def test_snoozing_past_the_next_slot_loses_that_slot(self):
        identity = self.recurring()
        nine = T0 + timedelta(hours=1)
        self.pass_at(nine + timedelta(minutes=1))
        # Snooze to day 2, 10:00: the day-2 09:00 slot is not fired separately; one firing at 10:00, then day 3.
        self.snooze(identity, nine + timedelta(days=1, hours=1))
        self.assertEqual(self.fired(identity, nine + timedelta(days=1, minutes=1)), 0)
        self.assertEqual(self.fired(identity, nine + timedelta(days=1, hours=1, minutes=1)), 1)
        after = self.view(identity)
        self.assertEqual((after['due_at'], after['next_at']), (at(nine + timedelta(days=1, hours=1)), at(nine + timedelta(days=2))))

    def test_cancel_of_a_due_recurring_reminder_ends_the_series_and_closes_the_occurrence(self):
        identity = self.recurring()
        nine = T0 + timedelta(hours=1)
        self.pass_at(nine + timedelta(minutes=1))
        self.cancel(identity)
        gone = self.view(identity)
        self.assertEqual((gone['state'], gone['open'], gone['closes']), ('cancelled', False, ['cancelled']))
        self.assertEqual(self.fired(identity, nine + timedelta(days=3)), 0)

    def test_a_missed_recurring_slot_after_downtime_fires_once_with_the_latest_slot(self):
        identity = self.recurring()
        nine = T0 + timedelta(hours=1)
        self.assertEqual(self.fired(identity, nine + timedelta(days=3, minutes=1)), 1)
        caught = self.view(identity)
        self.assertEqual((caught['due_at'], caught['next_at'], caught['closes']),
                         (at(nine + timedelta(days=3)), at(nine + timedelta(days=4)), [None]))


if __name__ == '__main__':
    unittest.main()
