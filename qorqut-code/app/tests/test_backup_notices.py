"""What the owner is told about backups (``storage.backup_notices``): the rows, the texts, and closing a card.

A small store and stand-ins for the running service; the whole service has its own cases in ``test_backup_window``."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.storage import backup_notices as notices, maintenance_gate as gate
from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.storage.admission import RecoveryAdmission

from test_maintenance_gate import Case
from test_recovery_window import Disk

YEAR = datetime.now(timezone.utc).year
NO_GOOD = " There is no complete backup yet."
RAW = "/home/owner/private/settings.json"
GOOD = {"schema_version": 3, "complete": True}


def day(number, hour=12):
    return f"{YEAR}-06-{number:02d}T{hour:02d}:00:00.000000Z"


class NoticeCase(Case):
    def setUp(self):
        super().setUp()
        zone = mock.patch.dict(local_time._owner, {"name": "UTC"})
        zone.start()
        self.addCleanup(zone.stop)
        self.database = self.store()
        self.quiescer = SimpleNamespace(paused=None, paused_by=None, maintenance_gate=SimpleNamespace(window=("nightly", new_id())))
        self.runtime = SimpleNamespace(
            database=self.database, paths=self.paths, recovery_quiescer=self.quiescer, extension_gates={}, extension_registry=None,
            selection=SimpleNamespace(extensions=[SimpleNamespace(id="slack", services=lambda: (SimpleNamespace(name="slack_listener"),))]),
            application=SimpleNamespace(writer_admission=RecoveryAdmission()))

    def add(self, at, state="failed", code=None, *, manifest=None, details=None, path="/not/connected", message="x"):
        identity = new_id()
        error = DomainError(code, message, details=details).to_dict() if code else None
        self.execute("INSERT INTO backup_runs VALUES (?,?,?,1,NULL,?,?,1,?,?)",
                     (identity, path, state, json.dumps(manifest or {}), json.dumps(error) if error else None, at, at))
        return identity

    def texts(self):
        return [item["text"] for item in notices.view(self.runtime)["notices"]]


class Failures(NoticeCase):
    def test_nothing_to_tell(self):
        self.assertEqual(self.texts(), [])
        self.add(day(1), "complete", manifest=GOOD)
        self.add(day(2), code="cancelled")                          # the owner stopped it
        self.assertEqual(self.texts(), [])

    def test_the_time_of_the_backup_itself_decides_and_not_that_of_its_row(self):
        """The row keeps the time of the job's first try, and is written again when the backup is checked again."""
        self.add(day(9), "complete", manifest={**GOOD, "created_at": day(12)})
        self.add(day(10), "complete", manifest={**GOOD, "created_at": day(10)})
        self.add(day(11), code="timeout")
        self.assertEqual(self.texts(), [])
        self.add(day(13), code="backup_incomplete", details={"parts": ["Settings"]})
        self.assertEqual(self.texts(), ["The backup of 13 June did not finish. This part could not be saved: Settings. "
                                        "The last complete backup is from 12 June."])

    def test_a_failure_names_its_day_its_reason_and_the_last_complete_backup(self):
        self.add(day(12), code="timeout")
        self.assertEqual(self.texts(), ["The backup of 12 June did not finish. It took too long." + NO_GOOD])
        self.add(day(11), "complete", manifest=GOOD)
        self.assertEqual(self.texts(), ["The backup of 12 June did not finish. It took too long. The last complete backup is from 11 June."])
        self.add(day(13), "complete", manifest=GOOD)
        self.assertEqual(self.texts(), [])

    def test_only_a_backup_that_says_it_is_complete_counts_as_good(self):
        self.add(day(10), "complete", manifest={"schema_version": 2})                       # an earlier version's, with parts left out
        self.add(day(10), "complete", manifest={"schema_version": 3, "complete": "true"})
        self.add(day(10), "expired", manifest=GOOD)                 # it was good and is gone
        self.add(day(9), code="backup_incomplete")
        self.assertEqual(self.texts(), ["The backup of 9 June did not finish." + NO_GOOD])

    def test_an_open_session(self):
        for code, details in (("agent_sessions_open", None), ("recovery_not_quiescent", {"open_session": "agent"})):
            with self.subTest(code):
                self.execute("DELETE FROM backup_runs")
                self.add(day(13), code=code, details=details)
                self.assertEqual(self.texts(), [
                    "The backup of 13 June did not start, because an agent session was open. Close open sessions before the backup, "
                    "or choose another time." + NO_GOOD])

    def test_a_session_that_was_still_being_opened_at_every_try(self):
        self.add(day(13), code="sessions_opening")
        self.assertEqual(self.texts(), ["The backup of 13 June did not start, because an agent session was still being opened. Choose "
                                        "another time, or restart Qorqbot if this happens again." + NO_GOOD])

    def test_a_part_that_did_not_stop_has_the_name_the_owner_knows(self):
        for part, name in (("slack_listener", "slack"), ("native_chat", "Chat"), ("history", "history")):
            with self.subTest(part):
                self.execute("DELETE FROM backup_runs")
                self.add(day(13), code="recovery_not_quiescent", details={"part": part})
                self.assertEqual(self.texts(), [f"The backup of 13 June did not finish. A part of Qorqbot ({name}) did not stop in time."
                                                + NO_GOOD])
        self.runtime.extension_registry = SimpleNamespace(get=lambda key: SimpleNamespace(name="Slack"))
        self.assertEqual(notices.part_name(self.runtime, "slack_listener"), "Slack")

    def test_every_known_reason_is_a_sentence(self):
        for code, reason in notices.REASONS.items():
            self.execute("DELETE FROM backup_runs")
            self.add(day(13), code=code)
            begun = "start" if code == notices.NO_RECEIPT else "finish"
            self.assertEqual(self.texts(), [f"The backup of 13 June did not {begun}. {reason}{NO_GOOD}"])

    def test_what_the_backup_itself_says(self):
        """The part, else the sentence it wrote for the owner, else nothing: never the error's own text, which may hold a path."""
        told = "An extension change is unfinished. Start Qorqbot to finish it, then make the backup again."
        for code in ("backup_incomplete", "something_new"):
            for details, reason in (({"parts": ["Settings"], "owner_message": told}, " This part could not be saved: Settings."),
                                    ({"parts": ["Settings", "Context"]}, " These parts could not be saved: Settings, Context."),
                                    ({"parts": [], "owner_message": told}, " " + told),
                                    ({"parts": [None, 5], "owner_message": 5}, ""), ({"path": RAW}, ""), (None, "")):
                with self.subTest(code=code, details=details):
                    self.execute("DELETE FROM backup_runs")
                    self.add(day(13), code=code, details=details, message=RAW + " is invalid")
                    self.assertEqual(self.texts(), [f"The backup of 13 June did not finish.{reason}{NO_GOOD}"])

    def test_a_part_that_could_not_be_saved_is_not_called_one_that_did_not_stop(self):
        for more, reason in (({"parts": ["Settings"]}, " This part could not be saved: Settings."), ({}, "")):
            with self.subTest(more):
                self.execute("DELETE FROM backup_runs")
                self.add(day(13), code="backup_incomplete", details={"part": "settings", **more})
                self.assertEqual(self.texts(), [f"The backup of 13 June did not finish.{reason}{NO_GOOD}"])

    def test_the_day_is_the_owners_day(self):
        self.add(f"{YEAR - 1}-12-31T23:30:00.000000Z", code="timeout")
        self.assertIn(f"The backup of 31 December {YEAR - 1} ", self.texts()[0])
        with mock.patch.dict(local_time._owner, {"name": "Asia/Tokyo"}):
            self.assertIn("The backup of 1 January ", self.texts()[0])


class CutOff(NoticeCase):
    def cut_off(self):
        self.close()
        record = self.record()
        self.assertEqual(self.run_command()[0], 0)
        return record

    def test_each_one_is_told_also_when_its_backup_ends_well_later(self):
        record = self.cut_off()
        text = "The last backup was cut off because Qorqbot ended while it was running. Your data was not changed."
        self.assertEqual(self.texts(), [text])
        with self.database.read() as uow:
            row = dict(uow.connection.execute("SELECT * FROM backup_runs").fetchone())
        self.assertEqual((row["state"], json.loads(row["error_json"])["details"]["backup_id"]), ("failed", record["backup_id"]))
        self.assertNotEqual(row["id"], record["backup_id"])
        self.cut_off()
        self.cut_off()
        self.assertEqual(self.texts(), ["The last 3 backups were cut off because Qorqbot ended while they were running. "
                                        "Your data was not changed."])
        self.add(f"{YEAR + 1}-01-01T00:00:00.000000Z", "complete", manifest=GOOD)
        self.assertEqual(self.texts(), [                            # it does not go away by itself, but it is not the last any more
            "3 backups were cut off because Qorqbot ended while they were running. Your data was not changed. "
            f"The last complete backup is from 1 January {YEAR + 1}."])

    def test_a_good_backup_between_two_ends_the_count(self):
        for number in (1, 2, 4):
            self.add(day(number), code=notices.CUT_OFF)
        self.add(day(3), "complete", manifest=GOOD)
        self.assertEqual(self.texts(), ["The last backup was cut off because Qorqbot ended while it was running. "
                                        "Your data was not changed."])
        self.add(day(5), "complete", manifest=GOOD)
        self.assertEqual(self.texts(), ["A backup was cut off because Qorqbot ended while it was running. Your data was not changed. "
                                        "The last complete backup is from 5 June."])

    def test_no_row_when_the_closure_could_not_be_undone(self):
        self.close()
        self.record()
        with mock.patch.object(notices, "_insert", side_effect=DomainError("busy", "x")):
            self.assertEqual(self.run_command()[0], 1)
        self.assertEqual((self.row()["state"], self.texts()), ("closed", []))

    def test_a_restore_and_a_lock_of_an_older_version_are_no_cut_off_backup(self):
        self.close()
        self.assertEqual(self.run_command("open", "--database-not-from-a-backup")[0], 0)
        self.close(gate.FULL_RESTORE_MESSAGE)
        gate.record_finished_restore(self.paths, backup_id=new_id(), original_root=self.paths.operations, parts=[])
        self.assertEqual(self.run_command()[0], 0)
        self.assertEqual(self.texts(), [])


class Refused(NoticeCase):
    def capture(self, code="agent_sessions_open"):
        return {"state": "failed", "error": DomainError(code, "x").to_dict(),
                "request": {"requested_at": datetime(YEAR, 6, 13, 12, tzinfo=timezone.utc).timestamp()}}

    def test_it_is_remembered_once_with_the_time_it_was_asked_for(self):
        generation = new_id()
        for _ in range(2):
            notices.remember_refused(self.database, self.paths.runtime / "backups" / generation, generation, self.capture())
        with self.database.read() as uow:
            rows = [tuple(row) for row in uow.connection.execute("SELECT id, state, revision, created_at FROM backup_runs")]
        self.assertEqual(rows, [(generation, "failed", 1, day(13))])
        self.assertIn("The backup of 13 June did not start", self.texts()[0])

    def test_what_the_backup_itself_wrote_stays(self):
        generation = self.add(day(13), code="timeout")
        notices.remember_refused(self.database, self.paths.runtime, generation, self.capture())
        self.assertIn("It took too long.", self.texts()[0])

    def test_a_job_the_owner_stopped(self):
        notices.remember_refused(self.database, self.paths.runtime, new_id(), self.capture("cancelled"))
        self.assertEqual(notices.rows(self.database), [])


class Closing(NoticeCase):
    def test_a_closed_card_comes_back_only_for_a_new_failure(self):
        self.add(day(10), code="timeout")                           # an earlier one does not take its place
        failed, cut = self.add(day(13), code="timeout"), self.add(day(12), code=notices.CUT_OFF)
        self.assertEqual([item["id"] for item in notices.view(self.runtime)["notices"]], [cut, failed])
        self.assertEqual([item["id"] for item in notices.close(self.runtime, failed)["notices"]], [cut])
        self.assertEqual(notices.close(self.runtime, cut)["notices"], [])
        self.assertEqual(notices.close(self.runtime, cut)["notices"], [])           # closed in another browser before
        self.assertEqual(self.texts(), [])
        self.add(day(14), code="timeout")
        self.add(day(15), code=notices.CUT_OFF)
        self.assertEqual(len(self.texts()), 2)

    def test_only_a_failure_can_be_closed_and_only_while_changes_are_accepted(self):
        good, failed = self.add(day(1), "complete", manifest=GOOD), self.add(day(2), code="timeout")
        for identity in (good, new_id(), "paused:waiting:x"):
            with self.assertRaises(DomainError) as caught:
                notices.close(self.runtime, identity)
            self.assertEqual(caught.exception.code, "not_found")
        self.runtime.application.writer_admission.refuse_new()
        with self.assertRaises(DomainError) as caught:
            notices.close(self.runtime, failed)
        self.assertEqual((caught.exception.code, len(self.texts())), ("maintenance", 1))


class BothEnds(NoticeCase):
    def test_a_backup_that_failed_is_not_also_called_cut_off(self):
        """It failed, its closure of writes stayed, and the next start undid that."""
        failed = self.add(day(13), code="timeout")
        self.add(day(13, 13), code=notices.CUT_OFF, details={"backup_id": failed, "closed_by": "nightly"})
        self.assertEqual([item["id"] for item in notices.view(self.runtime)["notices"]], [failed])
        self.assertEqual(notices.close(self.runtime, failed)["notices"], [])
        other = self.add(day(14), code=notices.CUT_OFF, details={"backup_id": new_id(), "closed_by": "nightly"})
        card, = notices.view(self.runtime)["notices"]
        self.assertEqual((card["id"], card["text"][:26]), (other, "The last backup was cut of"))


class HeldByTheProcess(NoticeCase):
    """The disk takes no row: the running process tells of the backup until it does."""

    def setUp(self):
        super().setUp()
        self.identity, self.held, self.disk = new_id(), {}, Disk(self)
        self.runtime.maintenance_capture = SimpleNamespace(
            held=lambda: dict(self.held), maintenance=SimpleNamespace(backups=SimpleNamespace(destination=self.root / "elsewhere")))

    def hold(self, at, **error):
        seconds = datetime.fromisoformat(at).timestamp()
        self.held[self.identity] = {"state": "failed", "request": {"requested_at": seconds}, "ended_at": seconds + 60, "error": error}

    def test_the_card_is_the_one_its_row_gives_later(self):
        self.add(day(11), "complete", manifest=GOOD)
        self.add(day(12), code="timeout")
        self.hold(day(13), code="backup_incomplete", details={"owner_message": "The disk is full."})
        card, = notices.view(self.runtime)["notices"]
        self.assertEqual((card["id"], card["text"]), (self.identity, "The backup of 13 June did not finish. The disk is full. "
                                                      "The last complete backup is from 11 June."))
        notices.remember_refused(self.database, self.root / "elsewhere" / self.identity, self.identity, self.held[self.identity])
        self.assertEqual(notices.view(self.runtime)["notices"], [card])             # both know of it: one card
        self.held.clear()
        self.assertEqual(notices.view(self.runtime)["notices"], [card])
        self.assertEqual(notices.close(self.runtime, card["id"])["notices"], [])

    def test_an_older_or_a_cancelled_one_is_not_told(self):
        self.add(day(14), "complete", manifest=GOOD)
        self.hold(day(13), code="timeout")
        self.assertEqual(self.texts(), [])
        self.hold(day(15), code="cancelled")
        self.assertEqual(self.texts(), [])

    def test_it_is_closed_for_good_once_there_is_room(self):
        self.hold(day(13), code="timeout")
        self.disk.full = True
        with self.assertRaises(DomainError) as caught:
            notices.close(self.runtime, self.identity)
        self.assertEqual((caught.exception.code, caught.exception.message), ("storage_full", notices.UNWRITABLE))
        self.assertEqual(len(self.texts()), 1)
        self.disk.full = False
        self.assertEqual(notices.close(self.runtime, self.identity)["notices"], [])
        notices.remember_refused(self.database, self.root / "elsewhere" / self.identity, self.identity, self.held[self.identity])
        self.held.clear()
        self.assertEqual(self.texts(), [])


class Paused(NoticeCase):
    def pause(self, reason, part=None):
        self.quiescer.paused, self.quiescer.paused_by = reason, part
        item, = notices.view(self.runtime)["notices"][:1]
        self.assertEqual((item["kind"], item["id"]), ("paused", f"paused:{reason}:{part or ''}"))
        return item["text"]

    def test_each_reason(self):
        self.assertEqual(self.pause("waiting", "slack_listener"),
                         "A backup could not start because a part of Qorqbot (slack) did not stop in time. Changes are paused until it "
                         "does. If this is still shown after a few minutes, restart Qorqbot.")
        self.add(day(12), "complete", manifest=GOOD)                # yesterday's says nothing about this one
        failed = "A part of Qorqbot (Chat) did not start again after a backup. That backup did not finish. Changes are paused. Restart Qorqbot."
        self.assertEqual(self.pause("not_started", "native_chat"), failed)
        self.quiescer.maintenance_gate.window = ("nightly", self.add(day(13), code="timeout"))
        self.assertEqual(self.pause("not_started", "native_chat"), failed)
        self.quiescer.maintenance_gate.window = ("nightly", self.add(day(13), "complete"))
        self.assertEqual(self.pause("not_started", "native_chat"),
                         "The backup is finished, but a part of Qorqbot (Chat) did not start again. Changes are paused. Restart Qorqbot.")
        self.quiescer.maintenance_gate.window = ("recovery_admin", None)                # not known here how it ended
        self.assertEqual(self.pause("not_started", "native_chat"),
                         "A part of Qorqbot (Chat) did not start again after a backup. Changes are paused. Restart Qorqbot.")
        self.assertEqual(self.pause("closed"), "Changes have been paused since the last backup. Restart Qorqbot.")
        self.assertEqual(self.pause("unwritable"), "Changes have been paused since the last backup. Qorqbot could not write to its "
                         "database. The disk may be full. Free some space. Changes open again by themselves.")

    def test_a_replaced_database_names_a_step_that_works(self):
        why = "The database file was replaced while Qorqbot was running. "
        lost = "After a restart Qorqbot uses the new file, and your latest changes are not in it. "
        restore = 'Stop Qorqbot. Then restore a backup. The steps are in the guide, under "If Qorqbot does not start".'
        noticed_first = "Changes are paused, and no backup was made. " + why
        copy = "Copy what you need from the dashboard first. "
        self.assertEqual(self.pause("replaced"), noticed_first + lost + copy + "Then restart Qorqbot.")
        in_the_window = "Changes have been paused since the last backup. " + why
        with mock.patch.object(notices, "_reading", return_value=False):
            self.assertEqual(self.pause("replaced"), in_the_window + lost + "Restart Qorqbot.")
            self.close()                                            # the new file came out of a backup
            self.assertEqual(self.pause("replaced"), in_the_window + restore)
        with mock.patch.object(notices, "_reading", return_value=True):
            self.assertEqual(self.pause("replaced"), noticed_first + copy + restore)
        self.assertFalse(notices._reading(self.database))           # here the served file is the closed one itself


if __name__ == "__main__":
    unittest.main()
