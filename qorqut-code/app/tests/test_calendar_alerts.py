"""Time-critical owner reminders 15 and 5 minutes before each timed calendar event (qorqut/calendar/alerts.py)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError

from qorqut.calendar.alerts import CalendarAlerts, event_start
from qorqut.reminders import timing

from private_thread_runtime import build_runtime

ME = "me@example.com"


class FakeCalendar:
    def __init__(self):
        self.events, self.broken = [], False

    def config(self):
        return {"fastmail": {"provider": "fastmail", "identities": [ME]}}

    def provider(self, connection_id, config=None):
        if self.broken:
            raise DomainError("calendar_provider_error", "The calendar did not answer")
        calendar = self

        class Provider:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def calendars(self):
                return [{"id": "work"}]

            def events(self, args):
                return {"events": [dict(event) for event in calendar.events], "next_cursor": None}
        return Provider()


class CalendarAlertTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        runtime.application.policy.context_for = lambda principal, **kwargs: runtime.owner
        runtime.calendar = self.calendar = FakeCalendar()
        self.now, self.tick = datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc), 0.0
        runtime.reminders.clock = lambda: self.now
        self.alerts = CalendarAlerts(runtime, state_path=Path(directory.name) / "calendar-alerts.json", clock=lambda: self.now,
                                     monotonic=lambda: self.tick, spawn=lambda target: target())

    def event(self, identity, minutes, **fields):
        start = timing.stamp(self.now + timedelta(minutes=minutes)) if isinstance(minutes, int) else minutes
        return {"id": identity, "title": identity.title(), "start": start, "status": "confirmed", "attendees": [], **fields}

    def run_pass(self, *, read=True):
        if read:
            self.tick += 121          # past the read pace, so this pass reads the calendar again
        with self.runtime.database.transaction() as uow:
            self.alerts.apply(uow)    # the first pass starts the read; the (synchronous) read is used by the next pass
            self.alerts.apply(uow)

    def reminders(self):
        with self.runtime.database.read() as uow:
            # The owner's only: the reminder pass also enrolls the fixture's agents in their daily reminders.
            return [dict(row) for row in uow.connection.execute(
                "SELECT id,text,state,time_critical,recipient_id,next_at FROM reminders WHERE recipient_id=? ORDER BY next_at,id",
                (self.runtime.owner.principal.id,))]

    def test_two_time_critical_owner_reminders_per_timed_event_and_none_for_all_day_cancelled_or_declined(self):
        self.calendar.events = [
            self.event("call", 40), self.event("holiday", "2026-12-15"), self.event("dropped", 50, status="cancelled"),
            self.event("declined", 60, attendees=[{"email": ME.upper(), "status": "declined"}]),
            self.event("soon", 10, attendees=[{"email": ME, "status": "accepted"}])]
        self.run_pass()
        rows = self.reminders()
        owner = self.runtime.owner.principal.id
        self.assertEqual([(r["text"].split(" at ")[0], r["next_at"]) for r in rows], [
            ("In 5 min: Soon", timing.stamp(self.now + timedelta(minutes=5))),
            ("In 15 min: Call", timing.stamp(self.now + timedelta(minutes=25))),
            ("In 5 min: Call", timing.stamp(self.now + timedelta(minutes=35)))])
        self.assertTrue(all(r["time_critical"] == 1 and r["recipient_id"] == owner and r["state"] == "scheduled" for r in rows))
        self.run_pass()
        self.assertEqual(len(self.reminders()), 3, "a later read of the same events makes no second reminder")

    def test_a_moved_or_deleted_event_cancels_its_reminders(self):
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        first = {r["id"] for r in self.reminders()}
        self.calendar.events = [self.event("call", 70)]
        self.run_pass()
        rows = {r["id"]: r for r in self.reminders()}
        self.assertEqual({rows[i]["state"] for i in first}, {"cancelled"})
        moved = [r for i, r in rows.items() if i not in first]
        self.assertEqual(sorted(r["next_at"] for r in moved),
                         [timing.stamp(self.now + timedelta(minutes=55)), timing.stamp(self.now + timedelta(minutes=65))])
        self.calendar.events = []
        self.run_pass()
        self.assertEqual({r["state"] for r in self.reminders()}, {"cancelled"})

    def test_a_failed_read_cancels_nothing(self):
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        self.calendar.broken = True
        self.run_pass()
        self.assertEqual({r["state"] for r in self.reminders()}, {"scheduled"})

    def test_a_reminder_fires_due_and_is_cleared_once_its_event_starts(self):
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        self.now += timedelta(minutes=26)
        with self.runtime.database.transaction() as uow:
            self.assertEqual(self.runtime.reminders.reconcile(uow)["fired"], 1)
        self.assertEqual([r["state"] for r in self.reminders()], ["due", "scheduled"])
        self.now += timedelta(minutes=15)
        self.run_pass(read=False)
        self.assertEqual({r["state"] for r in self.reminders()}, {"cancelled"})

    def test_a_renamed_event_renames_its_scheduled_reminders(self):
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        self.calendar.events = [self.event("call", 40, title="Call with Nora")]
        self.run_pass()
        self.assertTrue(all(r["text"].startswith(("In 15 min: Call with Nora at ", "In 5 min: Call with Nora at "))
                            for r in self.reminders()))

    def test_event_start_reads_offsets_and_skips_dates(self):
        self.assertEqual(event_start("2026-12-15T10:00:00-05:00"), datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc))
        self.assertEqual(event_start("2026-12-15T15:00:00Z"), datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc))
        self.assertIsNone(event_start("2026-12-15"))
        self.assertIsNone(event_start("not a time"))


if __name__ == "__main__":
    unittest.main()
