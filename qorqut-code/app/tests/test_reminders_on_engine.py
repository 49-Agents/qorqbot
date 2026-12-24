"""Reminders as ``message`` schedules: the service functions, the engine's claim, and "nothing delivered twice"."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, new_id

from qorqut.reminders import firing, timing
from qorqut.reminders.service import ROWS, ReminderService
from qorqut.schedules.engine import ScheduleEngine

from private_thread_runtime import build_runtime

T0 = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)


def at(value):
    return timing.stamp(value)


class EngineReminderCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = build_runtime(Path(directory.name))
        self.addCleanup(self.runtime.database.close)
        self.now = T0
        self.service = self.runtime.reminders
        self.service.clock = lambda: self.now
        self.engine = ScheduleEngine(self.runtime, clock=lambda: self.now, interval=2.0)
        self.owner = self.runtime.owner

    def write(self, action):
        with self.runtime.database.transaction() as uow:
            return action(self.service, uow)

    def refused(self, action):
        with self.assertRaises(DomainError) as caught:
            self.write(action)
        return caught.exception.code

    def once(self, minutes, ctx=None, **payload):
        when = {"kind": "once", "at": at(self.now + timedelta(minutes=minutes))}
        return self.write(lambda s, uow: s.create(uow, ctx or self.owner, {"text": "Call Nora", **payload}, when))

    def row(self, identity):
        with self.runtime.database.read() as uow:
            return self.service.load(uow, identity)

    def occurrences(self, identity):
        with self.runtime.database.read() as uow:
            return [dict(r) for r in uow.connection.execute(
                "SELECT id,due_at,close_reason FROM reminder_occurrences WHERE reminder_id=? ORDER BY created_at,id", (identity,))]

    def agent_with_role(self, role):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.repository("principals").insert({"id": identity, "kind": "agent", "display_name": role})
            # Active profile names are unique and the fixture already holds one called after its session role.
            uow.repository("agent_profiles", project_id=None).insert({"agent_id": identity, "principal_id": identity, "name": f"{role}-{identity[:8]}",
                "workspace": "/synthetic/" + identity, "status": "active", "profile_json": {"name": role, "status": "active",
                "role": {"id": role}, "runtime": "claude-code", "scope": {"kind": "ecosystem", "global_capabilities": ["read_global_context"]}}})
        return identity


class ServiceFunctionTests(EngineReminderCase):
    def test_create_writes_both_rows_with_one_id_and_leaves_the_first_slot_to_the_engine(self):
        identity = self.once(30, id=new_id(), time_critical=True)
        with self.runtime.database.read() as uow:
            schedule = dict(uow.connection.execute("SELECT * FROM schedules WHERE id=?", (identity,)).fetchone())
            payload = dict(uow.connection.execute("SELECT * FROM reminders WHERE id=?", (identity,)).fetchone())
        self.assertEqual((schedule["action_kind"], schedule["status"], schedule["next_at"], schedule["legacy_ref"], schedule["revision"]),
                         ("message", "active", None, None, 1))
        self.assertEqual(json.loads(schedule["action_ref_json"]), {"reminder_id": identity, "target": "owner"})
        self.assertEqual(json.loads(schedule["when_json"]), {"kind": "once", "at": at(T0 + timedelta(minutes=30)), "timezone": "UTC"})
        self.assertEqual((payload["time_critical"], payload["creator_id"], payload["text"]), (1, self.owner.principal_id, "Call Nora"))
        self.engine.tick()
        self.assertEqual(self.row(identity)["next_at"], at(T0 + timedelta(minutes=30)))
        self.assertEqual(self.refused(lambda s, uow: s.create(uow, self.owner, {"id": identity, "text": "x"},
                                                              {"kind": "once", "at": at(T0 + timedelta(hours=1))})), "conflict")

    def test_create_refuses_a_past_time_a_bad_cron_an_interval_and_a_session_recipient(self):
        session = self.agent_with_role("session")
        for when in ({"kind": "once", "at": at(T0 - timedelta(minutes=1))}, {"kind": "cron", "cron": "99 * * * *", "timezone": "UTC"},
                     {"kind": "interval", "every": 1, "unit": "hours"}):
            self.assertEqual(self.refused(lambda s, uow: s.create(uow, self.owner, {"text": "x"}, when)), "validation_error")
        self.assertEqual(self.refused(lambda s, uow: s.create(uow, self.owner, {"text": "x", "recipient_id": session},
                                                              {"kind": "once", "at": at(T0 + timedelta(hours=1))})), "validation_error")

    def test_ordubashy_reaches_and_snoozes_every_reminder_and_a_session_none(self):
        # Ordubashy is the only agent that receives reminders and it reaches every one of them; a session reaches none.
        mine = self.once(5, recipient_id=self.runtime.coordinator.principal_id)
        other = self.once(5)
        until = at(T0 + timedelta(hours=1))
        self.write(lambda s, uow: s.snooze(uow, self.runtime.coordinator, mine, until))
        self.write(lambda s, uow: s.snooze(uow, self.runtime.coordinator, other, until))
        self.assertEqual(self.refused(lambda s, uow: s.snooze(uow, self.runtime.worker, mine, until)), "not_found")
        self.assertEqual(self.row(other)["next_at"], until)
        self.write(lambda s, uow: s.snooze(uow, self.owner, mine, until))
        self.assertEqual(self.row(mine)["next_at"], until)

    def test_edit_retime_closes_the_open_occurrence_and_sends_the_schedule_back_to_the_engine(self):
        identity = self.once(5)
        self.engine.tick()
        self.now += timedelta(minutes=6)
        self.engine.tick()
        before = self.row(identity)
        self.assertEqual(before["state"], "due")
        later = at(self.now + timedelta(hours=2))
        self.assertEqual(self.refused(lambda s, uow: s.edit(uow, self.owner, identity, {}, {"kind": "once", "at": later}, before["revision"] + 5)),
                         "revision_conflict")
        self.write(lambda s, uow: s.edit(uow, self.owner, identity, {"text": "Call Nora now"}, {"kind": "once", "at": later}, before["revision"]))
        after = self.row(identity)
        self.assertEqual((after["state"], after["generation"], after["text"], after["revision"], after["sched_status"]),
                         ("scheduled", 2, "Call Nora now", before["revision"] + 1, "active"))
        self.assertEqual(after["next_at"], later)          # derived until the engine has computed it
        self.assertEqual([o["close_reason"] for o in self.occurrences(identity)], ["rescheduled"])
        self.engine.tick()
        self.assertEqual(self.row(identity)["next_at"], later)
        self.now += timedelta(hours=2, seconds=1)
        self.engine.tick()
        self.assertEqual([o["close_reason"] for o in self.occurrences(identity)], ["rescheduled", None])

    def test_closing_a_task_ends_the_schedule_of_an_agent_to_agent_reminder_only(self):
        task = new_id()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) VALUES(NULL,?,'T','done',?,?,?)",
                                   (task, self.owner.principal_id, at(T0), at(T0)))
        link = json.dumps({"type": "task", "id": task, "project_id": None})
        agent_to_agent = self.once(30, ctx=self.runtime.coordinator, recipient_id=self.runtime.coordinator.principal_id)
        to_owner = self.once(30, ctx=self.runtime.coordinator, recipient_id=self.owner.principal_id)
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE reminders SET linked_item_json=? WHERE id IN (?,?)", (link, agent_to_agent, to_owner))
            self.assertEqual(self.service.release_task(uow, None, task), 1)
        self.assertEqual(self.row(agent_to_agent)["state"], "cancelled")
        self.assertEqual(self.row(agent_to_agent)["sched_status"], "ended")
        self.assertEqual(self.row(to_owner)["state"], "scheduled")


class ClaimAndNothingTwiceTests(EngineReminderCase):
    def test_a_claim_supersedes_the_open_occurrence_and_a_session_recipient_gets_nothing(self):
        identity = self.once(5)
        with self.runtime.database.transaction() as uow:
            first, outcome = firing.claim(uow.connection, identity, T0, T0)
            second, _ = firing.claim(uow.connection, identity, T0 + timedelta(minutes=1), T0 + timedelta(minutes=1))
        self.assertEqual(outcome, "claimed")
        self.assertEqual([o["close_reason"] for o in self.occurrences(identity)], ["superseded", None])
        self.assertEqual(self.row(identity)["current_occurrence_id"], second["occurrence_id"])
        session = self.agent_with_role("session")
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE reminders SET recipient_id=? WHERE id=?", (session, identity))
            self.assertEqual(firing.claim(uow.connection, identity, T0, T0), (None, "skipped_invalid"))

    def test_the_reminder_pass_no_longer_selects_due_reminders(self):
        identity = self.once(5)
        self.engine.tick()                              # the engine knows its next_at
        self.now += timedelta(minutes=10)               # long due
        self.assertFalse(hasattr(self.service, "fire_due"))
        with self.runtime.database.transaction() as uow:
            self.assertEqual(self.service.reconcile(uow), {"published": 0})
        self.assertEqual(self.occurrences(identity), [])
        self.assertEqual(len(self.engine.tick()), 1)    # only the engine makes the occurrence
        self.assertEqual(len(self.occurrences(identity)), 1)

    def migrated(self, *, recurring):
        """A reminder as the migration leaves a DUE one: schedule rows kept, one occurrence open, nothing else changed."""
        identity = self.once(5)
        self.engine.tick()
        self.now += timedelta(minutes=6)
        self.engine.tick()
        occurrence = self.row(identity)["current_occurrence_id"]
        with self.runtime.database.transaction() as uow:
            if recurring:
                uow.connection.execute("UPDATE schedules SET when_json=?, status='active', paused_reason=NULL, next_at=?, last_slot=NULL "
                                       "WHERE id=?", (json.dumps({"kind": "cron", "cron": "0 9 * * *", "timezone": "UTC"}),
                                                      at(self.now + timedelta(hours=20)), identity))
        return identity, occurrence

    def test_a_migrated_due_one_off_with_an_open_occurrence_is_not_claimed_again(self):
        identity, occurrence = self.migrated(recurring=False)
        for _ in range(3):
            self.now += timedelta(days=1)
            self.assertEqual(self.engine.tick(), [])
        self.assertEqual([(o["id"], o["close_reason"]) for o in self.occurrences(identity)], [(occurrence, None)])
        self.assertEqual(self.row(identity)["sched_status"], "paused")

    def test_a_migrated_due_recurring_reminder_fires_only_at_its_kept_next_slot(self):
        identity, occurrence = self.migrated(recurring=True)
        self.now += timedelta(hours=19)
        self.assertEqual(self.engine.tick(), [])
        self.assertEqual([o["id"] for o in self.occurrences(identity)], [occurrence])
        self.now += timedelta(hours=1, minutes=1)
        self.assertEqual(len(self.engine.tick()), 1)
        self.assertEqual([o["close_reason"] for o in self.occurrences(identity)], ["superseded", None])

    def test_dismiss_ends_a_one_off_and_the_engine_never_picks_it_again(self):
        identity = self.once(5)
        self.engine.tick()
        self.now += timedelta(minutes=6)
        self.engine.tick()
        occurrence = self.row(identity)["current_occurrence_id"]
        self.write(lambda s, uow: s.dismiss(uow, self.owner, identity, occurrence_id=occurrence))
        self.now += timedelta(days=2)
        self.assertEqual(self.engine.tick(), [])
        self.assertEqual((self.row(identity)["state"], len(self.occurrences(identity))), ("dismissed", 1))


if __name__ == "__main__":
    unittest.main()
