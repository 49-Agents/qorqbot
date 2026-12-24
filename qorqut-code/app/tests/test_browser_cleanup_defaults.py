"""Default enrollment and normal reminder lifecycle on isolated real stores."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import uuid4

from qorqut_operations.contracts import InvocationContext, Principal
from qorqut_operations.storage.database import Database
from qorqut.composition.assembly import host_assembly
from qorqut.reminders import defaults, firing, timing
from qorqut.reminders.service import ROWS, ReminderService
from qorqut.service.changes import ChangeFeed


class DefaultsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "operations.sqlite3"
        self.db = Database(self.path, assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        self.owner = str(uuid4())
        self.ctx = InvocationContext(Principal(self.owner, "human"))
        self.authorize = mock.Mock(return_value=SimpleNamespace(mode="allow"))
        app = SimpleNamespace(policy=SimpleNamespace(context_for=lambda *a, **kw: self.ctx),
                              current_context=lambda ctx, uow: ctx, authorize=self.authorize,
                              registry=SimpleNamespace(get=lambda name: name))
        self.service = ReminderService(SimpleNamespace(application=app, inbox=SimpleNamespace(clock=lambda: self.now)))
        with self.db.transaction() as uow:
            self.principal(uow, self.owner, "human")
            uow.repository("installation").insert({"id": "service", "installation_id": str(uuid4()),
                "owner_principal_id": self.owner, "created_at": timing.stamp(self.now), "updated_at": timing.stamp(self.now)})

    def principal(self, uow, identity, kind):
        uow.repository("principals").insert({"id": identity, "kind": kind, "display_name": identity,
            "active": 1, "created_at": timing.stamp(self.now), "updated_at": timing.stamp(self.now)})

    def agent(self, *, role="ordubashy", runtime="codex", status="active", malformed=False):
        identity = str(uuid4())
        with self.db.transaction() as uow:
            self.principal(uow, identity, "agent")
            profile = {"status": status, "scope": {"kind": "ecosystem"}, "role": {"id": role}, "runtime": runtime}
            uow.repository("agent_profiles", project_id=None).insert({"agent_id": identity, "principal_id": identity,
                "name": identity, "workspace": "/synthetic/" + identity,
                "status": status, "profile_json": [] if malformed else profile,
                "created_at": timing.stamp(self.now), "updated_at": timing.stamp(self.now)})
        return identity

    def reconcile(self):
        with self.db.transaction() as uow:
            return self.service.reconcile(uow)

    def reminders(self):
        with self.db.read() as uow:
            return [self.service.decode(r) for r in uow.connection.execute(f"SELECT * FROM ({ROWS}) ORDER BY recipient_id")]

    def test_ordubashy_on_every_runtime_enrolls_on_normal_pass_and_new_agents_follow(self):
        identities = [self.agent(role=role, runtime=runtime) for role, runtime in
                      [("ordubashy", "codex"), ("ordubashy", "claude-code"), ("ordubashy", "codex")]]
        # The Overseer has no browser and no reminder tools, a session is an on-demand run: neither gets a cleanup reminder.
        overseer = self.agent(role="learning-applier", runtime="claude-code")
        session = self.agent(role="session", runtime="claude-code")
        self.assertEqual(self.reminders(), [])  # construction/inspection is inert
        self.reconcile()
        self.assertEqual({r["recipient_id"] for r in self.reminders()}, set(identities))
        self.assertNotIn(overseer, {r["recipient_id"] for r in self.reminders()})
        self.assertNotIn(session, {r["recipient_id"] for r in self.reminders()})
        for row in self.reminders():
            self.assertEqual(row["state"], "scheduled")
            self.assertEqual(row["creator_id"], self.owner)
            self.assertFalse(row["time_critical"])
            self.assertLessEqual(len(row["text"]), 240)
            # Ordubashy is the only agent enrolled now: its daily occurrence is also its daily reconcile.
            self.assertEqual(row["text"], defaults.COORDINATOR_TEXT)
            first = timing.parse_stamp(row["next_at"])
            self.assertEqual(timing.first_slot_after(row["schedule"], row["timezone"], first) - first, timedelta(hours=24))
        self.assertIn("daily reconcile of open work", defaults.COORDINATOR_TEXT)
        self.assertIn("daily report", defaults.COORDINATOR_TEXT)
        self.assertTrue(defaults.COORDINATOR_TEXT.startswith("Daily browser cleanup:"))
        before = self.reminders()
        self.service.defaults = defaults.BrowserCleanupDefaults(self.service)  # simulated restart
        self.reconcile()
        self.assertEqual(self.reminders(), before)
        identities.append(self.agent())
        self.reconcile()
        self.assertEqual({r["recipient_id"] for r in self.reminders()}, set(identities))

    def test_cancel_edit_snooze_and_readdress_survive_restart(self):
        for action in ("cancel", "edit", "snooze", "readdress"):
            with self.subTest(action=action):
                identity = self.agent()
                self.reconcile()
                row = next(r for r in self.reminders() if r["recipient_id"] == identity)
                with self.db.transaction() as uow:
                    if action == "cancel":
                        self.service.cancel(uow, self.ctx, row["id"])
                    elif action == "snooze":
                        self.service.snooze(uow, self.ctx, row["id"], timing.stamp(self.now + timedelta(days=3)))
                    else:
                        self.service.edit(uow, self.ctx, row["id"], {"text": "Customized cleanup"} if action == "edit"
                                          else {"recipient_id": self.owner}, None, None)
                before = self.reminders()
                self.service.defaults = defaults.BrowserCleanupDefaults(self.service)
                self.reconcile()
                self.assertEqual(self.reminders(), before)

    def legacy(self, identity, *, cancelled=False):
        with self.db.transaction() as uow:
            task_id = str(uuid4())
            uow.repository("tasks", project_id=None).insert({"id": task_id, "title": defaults.LEGACY_TITLE,
                "status": "open", "created_by": self.owner, "created_at": timing.stamp(self.now),
                "updated_at": timing.stamp(self.now)})
            args = {"recipient_id": identity, "text": "Daily browser cleanup: follow the linked task."}
            when = {"kind": "cron", "cron": "23 4 * * *", "timezone": "America/La_Paz"}
            made = self.service.create(uow, self.ctx, args, when)
            uow.connection.execute("UPDATE reminders SET linked_item_json=? WHERE id=?",
                                   (json.dumps({"type": "task", "id": task_id, "project_id": None}), made))
            if cancelled:
                self.service.cancel(uow, self.ctx, made)
            row = dict(uow.connection.execute("SELECT * FROM reminders WHERE id=?", (made,)).fetchone())
        return row

    def test_adopts_existing_and_cancelled_series_without_changing_them(self):
        identities = [self.agent(), self.agent()]
        for identity, cancelled in zip(identities, (False, True)):
            self.legacy(identity, cancelled=cancelled)
        before = self.reminders()
        self.reconcile()
        self.assertEqual(self.reminders(), before)
        with self.db.transaction() as uow:
            for row in before:
                uow.connection.execute("UPDATE reminders SET text='Owner customization', linked_item_json=NULL WHERE id=?", (row["id"],))
        before = self.reminders()
        self.service.defaults = defaults.BrowserCleanupDefaults(self.service)
        self.reconcile()
        self.assertEqual(self.reminders(), before)

    def test_ambiguous_existing_series_are_not_duplicated(self):
        identity = self.agent()
        self.legacy(identity)
        self.legacy(identity)
        with self.assertLogs(defaults.LOG, level="WARNING"):
            self.reconcile()
        self.assertEqual(len(self.reminders()), 2)
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM browser_cleanup_enrollments").fetchone()[0], 0)

    def test_new_agents_share_existing_readable_cleanup_task(self):
        original = self.agent()
        saved = self.legacy(original)
        link = json.loads(saved["linked_item_json"])
        self.service.runtime.focus = SimpleNamespace(resolve=lambda ctx, ref, uow:
            uow.repository("tasks", project_id=None).get(ref["id"]))
        self.reconcile()
        newcomer = self.agent()
        self.reconcile()
        row = next(r for r in self.reminders() if r["recipient_id"] == newcomer)
        self.assertEqual(json.loads(row["linked_item_json"]), link)
        self.assertEqual(len(self.reminders()), 2)

    def test_unreadable_task_is_not_attached_to_new_default(self):
        self.legacy(self.agent())
        newcomer = self.agent()
        self.service.runtime.focus = SimpleNamespace(resolve=lambda *args: None)
        self.reconcile()
        row = next(r for r in self.reminders() if r["recipient_id"] == newcomer)
        self.assertIsNone(row["linked_item_json"])

    def test_inactive_retired_and_malformed_profiles_are_not_enrolled(self):
        self.agent(status="inactive")
        self.agent(role="retired-role")
        self.agent(malformed=True)
        self.reconcile()
        self.assertEqual(self.reminders(), [])

    def test_inactive_owner_does_not_seed(self):
        self.agent()
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE principals SET active=0 WHERE id=?", (self.owner,))
        self.reconcile()
        self.assertEqual(self.reminders(), [])

    def test_sessions_are_not_enrolled(self):
        self.agent(role="session")
        self.reconcile()
        self.assertEqual(self.reminders(), [])

    def test_the_watcher_and_the_learning_applier_are_not_enrolled_and_ordubashy_is(self):
        self.agent(role="watcher")
        self.agent(role="learning-applier")
        ordubashy = self.agent(role="ordubashy")
        self.reconcile()
        self.assertEqual([r["recipient_id"] for r in self.reminders()], [ordubashy])

    def test_retirement_does_not_reset_opt_out_on_reactivation(self):
        identity = self.agent()
        self.reconcile()
        row = self.reminders()[0]
        with self.db.transaction() as uow:
            self.service.cancel(uow, self.ctx, row["id"])
            uow.connection.execute("UPDATE principals SET active=0 WHERE id=?", (identity,))
        self.reconcile()
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE principals SET active=1 WHERE id=?", (identity,))
        self.reconcile()
        self.assertEqual(len(self.reminders()), 1)
        self.assertEqual(self.reminders()[0]["state"], "cancelled")

    def test_transaction_rollback_keeps_no_partial_enrollment(self):
        self.agent()
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.db.transaction() as uow:
                self.service.reconcile(uow)
                raise RuntimeError("rollback")
        self.assertEqual(self.reminders(), [])
        self.reconcile()
        self.assertEqual(len(self.reminders()), 1)

    def test_bounded_passes_eventually_enroll_everyone(self):
        identities = [self.agent() for _ in range(defaults.BATCH + 3)]
        self.reconcile()
        self.assertLessEqual(len(self.reminders()), defaults.BATCH)
        for _ in range(5):
            self.reconcile()
        self.assertEqual({r["recipient_id"] for r in self.reminders()}, set(identities))

    def test_failed_first_candidate_does_not_starve_later_agents(self):
        identities = sorted([self.agent(), self.agent()])
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json='[]' WHERE agent_id=?", (identities[0],))
        with mock.patch.object(defaults, "BATCH", 1):
            self.reconcile()
            self.assertEqual(self.reminders(), [])
            self.reconcile()
        self.assertEqual(self.reminders()[0]["recipient_id"], identities[1])

    def test_a_claimed_cleanup_is_dismissed_and_stays_scheduled_for_the_next_day(self):
        self.agent()
        self.reconcile()
        row = self.reminders()[0]
        slot = timing.parse_stamp(row["next_at"])
        with self.db.transaction() as uow:       # the engine's claim of the slot
            firing.claim(uow.connection, row["id"], slot, slot)
        due = self.reminders()[0]
        self.assertEqual((due["state"], due["due_at"]), ("due", row["next_at"]))
        with self.db.transaction() as uow:
            self.service.dismiss(uow, self.ctx, row["id"], occurrence_id=due["current_occurrence_id"])
        again = self.reminders()[0]
        self.assertEqual((again["state"], again["sched_status"]), ("scheduled", "active"))
        self.assertEqual(len(self.reminders()), 1)


if __name__ == "__main__":
    unittest.main()
