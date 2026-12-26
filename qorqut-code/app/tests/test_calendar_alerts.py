"""Time-critical owner reminders 15 and 5 minutes before each timed calendar event (qorqut/calendar/alerts.py)."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError

from qorqut.calendar.alerts import CalendarAlerts, event_start
from qorqut.reminders import delivery, timing
from qorqut.reminders.service import ROWS
from qorqut.schedules.engine import ScheduleEngine
from types import SimpleNamespace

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
        self.engine = ScheduleEngine(runtime, clock=lambda: self.now, interval=2.0)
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
            found = [self.runtime.reminders.decode(row) for row in uow.connection.execute(
                f"SELECT * FROM ({ROWS}) WHERE recipient_id=?", (self.runtime.owner.principal.id,))]
        keys = ("id", "text", "state", "time_critical", "recipient_id", "next_at", "sched_status")
        return sorted(({key: row[key] for key in keys} for row in found), key=lambda row: (row["next_at"] or "", row["id"]))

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

    def fire(self, minutes):
        """Let the engine compute the first slots, move the clock on and let it claim what is due."""
        self.engine.tick()
        self.now += timedelta(minutes=minutes)
        self.engine.tick()

    def occurrences(self):
        with self.runtime.database.read() as uow:
            return [row[0] for row in uow.connection.execute(
                "SELECT r.text FROM reminder_occurrences o JOIN reminders r ON r.id=o.reminder_id WHERE r.recipient_id=? "
                "ORDER BY o.created_at", (self.runtime.owner.principal.id,))]

    def test_an_event_that_moves_and_moves_back_fires_its_alerts_once(self):
        there, elsewhere = self.event("call", 40), self.event("call", 70)
        for event in (there, elsewhere, there, elsewhere, {**there, "title": "CALL"}):
            self.calendar.events = [event]
            self.run_pass()
        self.run_pass()
        live = [r for r in self.reminders() if r["state"] == "scheduled"]
        self.assertEqual([(r["text"].split(" at ")[0], r["next_at"]) for r in live], [
            ("In 15 min: CALL", timing.stamp(self.now + timedelta(minutes=25))),
            ("In 5 min: CALL", timing.stamp(self.now + timedelta(minutes=35)))])
        self.assertEqual(len(self.reminders()), 4)
        self.fire(26)
        self.engine.tick()
        self.assertEqual([text.split(" at ")[0] for text in self.occurrences()], ["In 15 min: CALL"])

    def test_a_declined_event_that_is_accepted_again_gets_its_alerts_back(self):
        for status in ("accepted", "declined", "accepted"):
            self.calendar.events = [self.event("call", 40, attendees=[{"email": ME, "status": status}])]
            self.run_pass()
        self.assertEqual([r["state"] for r in self.reminders()], ["scheduled", "scheduled"])

    def test_an_alert_that_fired_never_comes_back(self):
        there, service = self.event("call", 40), self.runtime.reminders
        self.calendar.events = [there]
        self.run_pass()
        self.fire(26)
        due = next(r["id"] for r in self.reminders() if r["state"] == "due")
        with self.runtime.database.transaction() as uow:      # put off to a time before the event
            service.snooze(uow, self.runtime.owner, due, timing.stamp(self.now + timedelta(minutes=8)))
        self.now -= timedelta(minutes=2)                      # its own time is ahead again
        for events in ([], [there]):
            self.calendar.events = events
            self.run_pass()
        self.assertEqual({r["id"]: r["state"] for r in self.reminders()}[due], "cancelled")
        self.assertEqual(sorted(r["state"] for r in self.reminders()), ["cancelled", "scheduled"])

    def test_an_alert_the_owner_cancelled_stays_cancelled(self):
        there = self.event("call", 40)
        self.calendar.events = [there]
        self.run_pass()
        first, second = [r["id"] for r in self.reminders()]
        with self.runtime.database.transaction() as uow:
            self.runtime.reminders.cancel(uow, self.runtime.owner, first)
        for events in ([there], [], [there]):
            self.calendar.events = events
            self.run_pass()
        self.assertEqual({r["id"]: r["state"] for r in self.reminders()}, {first: "cancelled", second: "scheduled"})

    def test_a_failed_read_cancels_nothing(self):
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        self.calendar.broken = True
        self.run_pass()
        self.assertEqual({r["state"] for r in self.reminders()}, {"scheduled"})

    def test_a_reminder_fires_due_and_is_cleared_once_its_event_starts(self):
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        self.engine.tick()                                   # the engine computes the first slot of each new alert
        self.now += timedelta(minutes=26)
        self.engine.tick()                                   # the 15-minute alert is claimed
        self.assertEqual([r["state"] for r in self.reminders()], ["due", "scheduled"])
        self.now += timedelta(minutes=15)
        self.run_pass(read=False)
        self.assertEqual({r["state"] for r in self.reminders()}, {"cancelled"})

    def test_alerts_are_message_schedules_with_the_same_id(self):
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        with self.runtime.database.read() as uow:
            rows = [dict(r) for r in uow.connection.execute(
                "SELECT s.id, s.action_kind, s.status, s.next_at, s.when_json, s.action_ref_json FROM schedules s "
                "JOIN reminders r ON r.id=s.id WHERE r.recipient_id=? ORDER BY s.id", (self.runtime.owner.principal.id,))]
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["action_kind"] for r in rows}, {"message"})
            self.assertEqual({r["status"] for r in rows}, {"active"})
            self.assertEqual({r["next_at"] for r in rows}, {None})            # the engine computes the first slot
            self.assertEqual({json.loads(r["action_ref_json"])["target"] for r in rows}, {"owner"})
            self.assertEqual({json.loads(r["when_json"])["kind"] for r in rows}, {"once"})
        self.assertEqual({r["id"] for r in self.reminders()}, {r["id"] for r in rows})

    def test_a_due_alert_is_claimed_in_one_engine_pass_and_published_to_the_owner_in_one_reminder_pass(self):
        """The condition for the owner's time-critical path: the same firing time, time_critical kept, the owner delivery
        (the transport gets the occurrence with its urgency; Telegram's own admit keeps it current) and the latency: one
        engine pass claims, one reminder pass publishes."""
        sent = []

        class Transport:
            def publish(self, uow, payload, service):
                sent.append({"source_kind": delivery.OUTBOX_SOURCE, "source_key": payload["occurrence_id"], "text": payload["text"],
                             "time_critical": payload["time_critical"], "due_at": payload["due_at"]})
                return {"kind": "telegram", "outbox_id": "outbox-1"}
        transport = Transport()
        extension = SimpleNamespace(id="telegram", owner_notifications=lambda: transport)
        self.runtime.selection = SimpleNamespace(extensions=(extension,), owner_transport=lambda: (extension, transport))
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        self.engine.tick()
        fifteen = timing.stamp(self.now + timedelta(minutes=25))
        self.assertEqual([r["next_at"] for r in self.reminders()][0], fifteen)
        # One second after the 15-minute slot: a single engine pass claims it ...
        self.now += timedelta(minutes=25, seconds=1)
        self.assertEqual(len(self.engine.tick()), 1)
        with self.runtime.database.read() as uow:
            occurrences = [dict(r) for r in uow.connection.execute("SELECT id,due_at,receipt_json FROM reminder_occurrences "
                "WHERE reminder_id IN (SELECT id FROM reminders WHERE recipient_id=?)", (self.runtime.owner.principal.id,))]
        self.assertEqual([(o["due_at"], o["receipt_json"]) for o in occurrences], [(fifteen, None)])
        # ... and a single reminder pass publishes it to the owner's transport.
        with self.runtime.database.transaction() as uow:
            self.assertEqual(self.runtime.reminders.reconcile(uow)["published"], 1)
        self.assertEqual(sent, [{"source_kind": "reminder_occurrence", "source_key": occurrences[0]["id"],
                                 "text": sent[0]["text"], "time_critical": True, "due_at": fifteen}])
        self.assertTrue(sent[0]["text"].startswith("In 15 min: Call at "))
        with self.runtime.database.read() as uow:
            row = [r for r in self.reminders() if r["state"] == "due"][0]
            viewed = self.runtime.reminders.view(self.runtime.owner, self.runtime.reminders.load(uow, row["id"]), uow,
                                                 self.runtime.reminders.memo())
            self.assertTrue(viewed["time_critical"])                                # the dashboard's Focus/chime flag
            self.assertEqual((viewed["state"], viewed["occurrence_id"]), ("due", occurrences[0]["id"]))
        # Telegram's pre-send check still sees the occurrence as current.
        import sys
        package = str(Path(__file__).resolve().parents[2] / "extensions" / "telegram" / "code")
        sys.path.insert(0, package)
        self.addCleanup(sys.path.remove, package)
        from qorqut_telegram.notifications import OwnerNotifications
        admit = OwnerNotifications(SimpleNamespace(runtime=self.runtime))
        with self.runtime.database.read() as uow:
            self.assertIsNone(admit.admit(uow, {"source_key": occurrences[0]["id"]}))

    def test_a_renamed_event_renames_its_scheduled_reminders(self):
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        self.calendar.events = [self.event("call", 40, title="Call with Nora")]
        self.run_pass()
        self.assertTrue(all(r["text"].startswith(("In 15 min: Call with Nora at ", "In 5 min: Call with Nora at "))
                            for r in self.reminders() if r["state"] == "scheduled"))
        self.assertEqual(sum(r["state"] == "scheduled" for r in self.reminders()), 2)

    def test_one_event_seen_through_two_connections_makes_one_reminder_per_lead(self):
        # A Google calendar read directly and again through Fastmail: different ids, same start and title.
        start = self.now + timedelta(minutes=40)
        self.calendar.events = [
            self.event("b2c3d4e5", timing.stamp(start), title="Call with Omar"),
            self.event("https://caldav.example/0a1b/1234567i-b2c3d4e5@google.com.ics",
                       start.astimezone(timezone(timedelta(hours=1))).isoformat(), title="Call  with Omar")]
        self.run_pass()
        self.assertEqual([r["text"].split(" at ")[0] for r in self.reminders()],
                         ["In 15 min: Call with Omar", "In 5 min: Call with Omar"])
        self.calendar.events = self.calendar.events[1:]     # one copy is gone: the other still holds the reminders
        self.run_pass()
        self.assertEqual({r["state"] for r in self.reminders()}, {"scheduled"})

    def test_an_alert_falling_between_two_clock_readings_is_made_and_the_pass_is_kept(self):
        """The pass reads the clock once; the service used to read it again for its future check, so an alert in between was
        refused and rolled back every create and cancel of that pass."""
        self.calendar.events = [self.event("old", 40)]
        self.run_pass()
        old = {r["id"] for r in self.reminders()}
        # Its 15-minute alert is 0.5 s ahead of the pass's reading and 0.5 s behind the service's later one.
        self.calendar.events = [self.event("old", 70), self.event("racing", timing.stamp(self.now + timedelta(minutes=15, milliseconds=500)))]
        self.tick += 121
        readings = []
        real = self.now

        def clock():
            readings.append(1)
            return real if len(readings) == 1 else real + timedelta(seconds=1)
        self.runtime.reminders.clock = clock
        with self.runtime.database.transaction() as uow:
            self.alerts.apply(uow)                                   # starts and finishes the (synchronous) read, then applies it
        rows = {r["id"]: r for r in self.reminders()}
        self.assertEqual({rows[i]["state"] for i in old}, {"cancelled"}, "the moved event's old alerts were cancelled in the same pass")
        racing = [r for r in rows.values() if r["text"].startswith("In 15 min: Racing")]
        self.assertEqual(len(racing), 1, "the racing alert was made")
        self.assertEqual(len([r for r in rows.values() if r["state"] == "scheduled" and "Old" in r["text"]]), 2)

    def test_one_alert_that_cannot_be_made_never_rolls_back_the_pass(self):
        self.calendar.events = [self.event("old", 40)]
        self.run_pass()
        old = {r["id"] for r in self.reminders()}
        self.calendar.events = [self.event("old", 70), self.event("bad", 50), self.event("good", 60)]
        real = self.runtime.reminders.create

        def create(uow, ctx, payload, when, now=None):
            if "Bad" in payload["text"]:
                raise DomainError("validation_error", "Choose a time in the future")
            return real(uow, ctx, payload, when, **({} if now is None else {"now": now}))
        self.runtime.reminders.create = create
        self.run_pass()
        rows = {r["id"]: r for r in self.reminders()}
        self.assertEqual({rows[i]["state"] for i in old}, {"cancelled"})
        self.assertTrue(any("Good" in r["text"] for r in rows.values()))
        self.assertFalse(any("Bad" in r["text"] for r in rows.values()))
        self.runtime.reminders.create = real
        self.run_pass()
        self.assertTrue(any("Bad" in r["text"] for r in self.reminders()), "the next pass makes it")

    def test_a_paused_alert_is_still_cancelled_and_tracked(self):
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        first = {r["id"] for r in self.reminders()}
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE schedules SET status='paused', paused_reason='by hand' WHERE id IN (%s)" % ",".join("?" * len(first)), tuple(first))
        self.assertEqual({r["state"] for r in self.reminders()}, {"paused"})
        self.calendar.events = [self.event("call", 40, title="Call with Nora")]
        self.run_pass()
        rows = {r["id"]: r for r in self.reminders()}
        self.assertEqual({rows[i]["state"] for i in first}, {"cancelled"}, "the paused alerts of the renamed event were cancelled")
        renamed = {i for i, r in rows.items() if i not in first}
        self.assertTrue(all(rows[i]["text"].startswith(("In 15 min: Call with Nora", "In 5 min: Call with Nora")) for i in renamed))
        self.calendar.events = [self.event("call", 70, title="Call with Nora")]
        self.run_pass()
        rows = {r["id"]: r for r in self.reminders()}
        self.assertEqual({rows[i]["state"] for i in renamed}, {"cancelled"}, "the alerts of the moved event were cancelled")
        self.assertEqual(len([r for i, r in rows.items() if i not in first | renamed and r["state"] == "scheduled"]), 2)

    def test_a_claimed_alert_wakes_the_publisher_once_after_the_engine_commits(self):
        woken = []
        self.runtime.inbox_nudges = SimpleNamespace(wake=lambda: woken.append(1))
        self.calendar.events = [self.event("call", 40)]
        self.run_pass()
        self.engine.tick()
        self.assertEqual(woken, [], "nothing claimed yet")
        self.now += timedelta(minutes=25, seconds=1)
        self.assertEqual(len(self.engine.tick()), 1)
        self.assertEqual(woken, [1])
        self.engine.tick()
        self.assertEqual(woken, [1], "an idle pass wakes nothing")

    def test_event_start_reads_offsets_and_skips_dates(self):
        self.assertEqual(event_start("2026-12-15T10:00:00-05:00"), datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc))
        self.assertEqual(event_start("2026-12-15T15:00:00Z"), datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc))
        self.assertIsNone(event_start("2026-12-15"))
        self.assertIsNone(event_start("not a time"))


if __name__ == "__main__":
    unittest.main()
