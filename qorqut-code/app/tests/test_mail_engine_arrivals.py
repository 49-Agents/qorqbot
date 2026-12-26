"""The ``mail_arrivals`` service: ONE merged inbox note at most every 10 minutes for the configured Ordubashy, through the
real inbox service."""
import dataclasses
import json
import logging
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

import no_real_clients  # noqa: E402,F401 - before every product import
from private_thread_runtime import build_runtime, invoke  # noqa: E402
from qorqut_operations.contracts import DomainError, new_id  # noqa: E402

from qorqut.extensions import SourceHandlers  # noqa: E402
from qorqut.inbox.service import InboxService  # noqa: E402
from qorqut.transport.mcp_presentation import present  # noqa: E402
from qorqut.mail_engine import arrivals as arrivals_module  # noqa: E402
from qorqut.mail_engine.arrivals import CURSOR_FILE, EVENT_TYPE, SOURCE_TYPE, Arrivals, source_handler  # noqa: E402

START = 1_000_000.0
SPACING = 600.0


class FakeSource:
    """An arrival source with a list of mail; ``seq`` is the position in it, counted from 1."""

    def __init__(self, name="fake"):
        self.name, self.mail, self.base, self.calls, self.fail = name, [], 0, [], None
        self.latest_override = "unset"

    def add(self, address="me@example.com", sender="Ann <ann@example.com>", subject="Hello", account_id="g1", **more):
        self.mail.append({"seq": self.base + len(self.mail) + 1, "account_id": account_id, "address": address,
                          "sender": sender, "subject": subject, **more})

    def arrivals(self, after, limit):
        self.calls.append((after, limit))
        if self.fail is not None:
            raise self.fail
        latest = self.base + len(self.mail)
        if self.latest_override != "unset":
            latest = self.latest_override
        return {"items": [m for m in self.mail if m["seq"] > after][:limit], "latest": latest}


class MailArrivalsCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.tmp = Path(self.directory.name)
        self.runtime = build_runtime(self.tmp)
        self.addCleanup(self.runtime.database.close)      # before the folder goes: Windows keeps an open file
        self.runtime.paths.instance_root = self.tmp / "instance"
        self.source = FakeSource()
        self.now = [START]
        self.arrivals = self.writer([self.source])
        self.consumer = new_id()
        self.inbox = InboxService(self.runtime.application, SimpleNamespace(), sources=SourceHandlers([source_handler()])).register()

    # -- helpers ---------------------------------------------------------------------------------------------------
    def writer(self, sources, **options):
        return Arrivals(self.runtime, sources=sources, clock=lambda: self.now[0], **options)

    def events(self):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute(
                "SELECT * FROM inbox_events WHERE source_type=? ORDER BY id", (SOURCE_TYPE,))]

    def mail_of(self, event):
        return json.loads(event["visibility_json"])["mail"]

    def pending(self, ctx):
        return invoke(self.runtime, "inbox_list", {"consumer_id": self.consumer}, ctx=ctx)["items"]

    def file(self):
        path = self.runtime.paths.instance_root / "private" / "extensions" / "mail" / CURSOR_FILE
        return json.loads(path.read_text()) if path.exists() else None

    def cursors(self):
        data = self.file()
        return {name: state["seq"] for name, state in data["cursors"].items()} if data else None

    def first_pass(self):
        """The source's first look: it only learns where the mail stands."""
        self.assertEqual(self.arrivals.run_once(), 0)

    def started(self, *, before=1):
        for _ in range(before):
            self.source.add(subject="Before")
        self.first_pass()

    def later(self, seconds):
        self.now[0] += seconds


class RefusedAccounts(MailArrivalsCase):
    def test_the_cards_are_brought_up_to_date_only_when_a_refusal_begins_or_ends(self):
        states, kept = ["ready"], []
        def accounts():
            if states[0] is None:
                raise DomainError("operation_unavailable", "The mail engine is not running")
            return [{"account_id": "g1", "state": states[0]}]
        mailbox, other = (SimpleNamespace(id=name, mail_accounts=lambda found=found: found)
                          for name, found in (("google", ({"kind": "gmail"},)), ("other", ())))
        runtime = SimpleNamespace(extension_setups=SimpleNamespace(kept=kept.append),
                                  selection=SimpleNamespace(extensions=(mailbox, other), ready=lambda ext_id: True))
        arrivals = Arrivals(runtime, engine=SimpleNamespace(accounts=accounts))
        seen = []
        for state in ("ready", "ready", "reconnect_required", "reconnect_required", None, "reconnect_required", "ready"):
            states[0] = state
            arrivals.look_at_accounts()
            seen.append(len(kept))
        self.assertEqual((seen, set(kept)), ([1, 1, 2, 2, 2, 2, 3], {"google"}))


class FirstSeen(MailArrivalsCase):
    def test_a_source_seen_first_starts_at_its_latest_and_notes_nothing(self):
        self.source.add(subject="Old one")
        self.source.add(subject="Old two")
        self.first_pass()
        self.assertEqual(self.events(), [])
        self.assertEqual(self.cursors(), {"fake": 2})
        self.assertEqual(self.source.calls, [(0, 1)])

    def test_the_cursor_file_is_private_and_holds_only_counts_and_the_note_time(self):
        self.source.add()
        self.first_pass()
        path = self.runtime.paths.instance_root / "private" / "extensions" / "mail" / CURSOR_FILE
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertNotIn("example.com", path.read_text())
        self.assertIsNone(self.file()["last_note_at"])

    def test_a_missing_or_damaged_cursor_file_is_no_cursors_and_notes_nothing(self):
        self.source.add()
        self.first_pass()
        path = self.runtime.paths.instance_root / "private" / "extensions" / "mail" / CURSOR_FILE
        self.source.add(subject="While the file is damaged")
        path.write_text("{ not json")
        self.assertEqual(self.arrivals.run_once(), 0)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.cursors(), {"fake": 2})

    def test_an_engine_that_does_not_know_arrivals_changes_nothing(self):
        self.source.latest_override = None
        self.assertEqual(self.arrivals.run_once(), 0)
        self.assertIsNone(self.cursors())
        self.source.latest_override = "unset"
        self.source.add()
        self.first_pass()
        self.source.latest_override = None
        self.source.add(subject="Not asked")
        self.assertEqual(self.arrivals.run_once(), 0)
        self.assertEqual(self.cursors(), {"fake": 1})

    def test_a_source_seen_first_is_baselined_at_once_even_when_no_note_may_be_written_yet(self):
        self.started()
        self.source.add()
        self.arrivals.run_once()                                   # a note is written, the 10 minutes start
        later = FakeSource("later")
        later.add(subject="Already there")
        arrivals = self.writer([self.source, later])
        self.later(5)
        arrivals.run_once()
        self.assertEqual(self.cursors()["later"], 1)
        later.add(subject="New")
        self.later(SPACING)
        self.assertEqual(arrivals.run_once(), 1)
        self.assertEqual(self.mail_of(self.events()[-1])["count"], 1)


class Notes(MailArrivalsCase):
    def test_new_mail_in_one_mailbox_is_one_event_with_the_senders_and_subjects(self):
        self.started()
        self.source.add(sender="Ann <ann@example.com>", subject="Lunch?")
        self.source.add(sender="Bob <bob@example.com>", subject="Invoice 7")
        self.assertEqual(self.arrivals.run_once(), 1)
        [event] = self.events()
        self.assertEqual((event["event_type"], event["summary"]), (EVENT_TYPE, "2 new mails"))
        self.assertIsNone(event["project_id"])
        mail = self.mail_of(event)
        self.assertEqual(mail["mailboxes"], [{"address": "me@example.com", "count": 2, "messages": [
            {"sender": "Ann <ann@example.com>", "subject": "Lunch?"}, {"sender": "Bob <bob@example.com>", "subject": "Invoice 7"}]}])
        self.assertEqual((mail["count"], mail["shown"], mail["more"]), (2, 2, 0))
        self.assertEqual(self.cursors(), {"fake": 3})
        self.assertEqual(self.file()["last_note_at"], START)

    def test_one_mail_reads_as_one_new_mail(self):
        self.started()
        self.source.add()
        self.arrivals.run_once()
        self.assertEqual(self.events()[0]["summary"], "1 new mail")

    def test_more_than_twenty_are_listed_as_twenty_and_how_many_more(self):
        self.started()
        for number in range(25):
            self.source.add(subject=f"Subject {number}")
        self.arrivals.run_once()
        [event] = self.events()
        mail = self.mail_of(event)
        self.assertEqual(len(mail["mailboxes"][0]["messages"]), 20)
        self.assertEqual((mail["count"], mail["shown"], mail["more"], mail["and_more"]), (25, 20, 5, "and 5 more"))
        self.assertEqual(mail["mailboxes"][0]["count"], 25)
        self.assertEqual(event["summary"], "25 new mails")
        self.assertEqual(mail["mailboxes"][0]["messages"][19]["subject"], "Subject 19")

    def test_more_mail_than_one_page_is_read_over_several_pages_into_one_note(self):
        self.started()
        for number in range(450):
            self.source.add(subject=f"S{number}")
        self.arrivals.run_once()
        [event] = self.events()
        self.assertEqual(self.mail_of(event)["count"], 450)
        self.assertEqual(self.cursors(), {"fake": 451})

    def test_no_body_or_other_field_of_the_mail_reaches_the_event(self):
        self.started()
        self.source.add(body="THE SECRET BODY", message_id="<id@example.com>", thread_id="t1", received_at="2031-05-17T10:00:00Z")
        self.arrivals.run_once()
        text = json.dumps(self.events()[0])
        for word in ("SECRET", "<id@", "t1", "2031-05-17"):
            self.assertNotIn(word, text)

    def test_sender_and_subject_are_one_short_printable_line(self):
        self.started()
        self.source.add(sender="Eve\n‮<eve@example.com>\x00", subject="Line one\r\nLine two\t" + "x" * 500)
        self.arrivals.run_once()
        message = self.mail_of(self.events()[0])["mailboxes"][0]["messages"][0]
        for value in message.values():
            self.assertTrue(value.isprintable(), value)
            self.assertNotIn("\n", value)
        self.assertLessEqual(len(message["subject"]), 200)
        self.assertTrue(message["subject"].startswith("Line one Line two x"))

    def test_the_pass_after_a_crash_between_the_event_and_the_save_repeats_no_note(self):
        self.started()
        self.source.add(subject="Crash")
        with mock.patch.object(self.arrivals, "_save", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.arrivals.run_once()                           # the event was written, the cursors and the time not
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.cursors(), {"fake": 1})
        self.assertIsNone(self.file()["last_note_at"])
        self.later(61)
        self.assertEqual(self.arrivals.run_once(), 0)             # the same mail: only recorded as noted
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.cursors(), {"fake": 2})
        self.assertEqual(self.file()["last_note_at"], START + 61)

    def test_a_source_whose_numbering_went_back_starts_again_and_notes_nothing_but_a_later_note_is_not_dropped(self):
        self.started()
        self.source.add()
        self.arrivals.run_once()
        self.assertEqual(len(self.events()), 1)
        self.source.mail, self.source.base = [], 0          # a new database: numbering from the start
        self.source.add(subject="First of the new database")
        self.later(SPACING)
        self.assertEqual(self.arrivals.run_once(), 0)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.cursors(), {"fake": 1})
        self.source.add(subject="Second")                     # seq 2 again: the same numbers as the first note's
        self.assertEqual(self.arrivals.run_once(), 1)
        self.assertEqual(len(self.events()), 2)

    def test_mail_that_was_all_pruned_moves_the_cursor_without_a_note(self):
        self.started(before=3)
        self.source.base = 10                                  # the engine numbered on, the rows are gone
        self.assertEqual(self.arrivals.run_once(), 0)
        self.assertEqual(self.cursors(), {"fake": 10 + len(self.source.mail)})

    def test_no_configured_ordubashy_no_event_no_note_time_and_the_next_mail_is_noted_at_once(self):
        self.started()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL")
        self.source.add()
        self.assertEqual(self.arrivals.run_once(), 0)
        self.assertEqual(self.events(), [])
        self.assertIsNone(self.file()["last_note_at"])
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=?", (self.runtime.coordinator.principal_id,))
        self.source.add(subject="Now someone is there")
        self.later(1)
        self.assertEqual(self.arrivals.run_once(), 1)


class Throttle(MailArrivalsCase):
    """At most ONE note per 10 minutes in total, across all sources and mailboxes."""

    def test_the_first_note_is_written_at_once_and_the_next_waits_ten_minutes(self):
        self.started()
        self.source.add(subject="First")
        self.assertEqual(self.arrivals.run_once(), 1)
        self.source.add(subject="Second")
        for seconds in (1, 60, 300, 599):
            self.now[0] = START + seconds
            self.assertEqual(self.arrivals.run_once(), 0, seconds)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.cursors(), {"fake": 2})          # kept collecting: the cursor did not move

    def test_at_exactly_600_seconds_the_note_is_written_and_599_point_9_is_not(self):
        self.started()
        self.source.add()
        self.arrivals.run_once()
        self.source.add()
        self.now[0] = START + 599.9
        self.assertEqual(self.arrivals.run_once(), 0)
        self.now[0] = START + 600.0
        self.assertEqual(self.arrivals.run_once(), 1)

    def test_everything_that_came_in_the_meantime_is_one_merged_note(self):
        self.started()
        self.source.add(subject="First")
        self.arrivals.run_once()
        for number in range(4):
            self.later(100)
            self.source.add(subject=f"Meanwhile {number}")
            self.arrivals.run_once()
        self.assertEqual(len(self.events()), 1)
        self.now[0] = START + 600
        self.assertEqual(self.arrivals.run_once(), 1)
        first, second = self.events()
        self.assertEqual(second["summary"], "4 new mails")
        self.assertEqual([m["subject"] for m in self.mail_of(second)["mailboxes"][0]["messages"]], [f"Meanwhile {n}" for n in range(4)])
        self.assertEqual(self.file()["last_note_at"], START + 600)

    def test_no_mail_when_the_ten_minutes_are_up_is_no_note_and_the_next_mail_is_noted_at_once(self):
        self.started()
        self.source.add()
        self.arrivals.run_once()
        self.later(5000)
        self.assertEqual(self.arrivals.run_once(), 0)
        self.assertEqual(self.file()["last_note_at"], START)
        self.source.add(subject="Late")
        self.later(1)
        self.assertEqual(self.arrivals.run_once(), 1)

    def test_two_sources_and_two_mailboxes_are_one_note_with_a_line_for_each_mailbox(self):
        second = FakeSource("second")
        arrivals = self.writer([self.source, second])
        self.source.add(address="a@example.com", account_id="ga")
        second.add(address="c@example.com", account_id="gc")
        arrivals.run_once()
        self.source.add(address="a@example.com", account_id="ga", subject="A1")
        self.source.add(address="b@example.com", account_id="gb", subject="B1")
        self.source.add(address="a@example.com", account_id="ga", subject="A2")
        second.add(address="c@example.com", account_id="gc", subject="C1")
        self.assertEqual(arrivals.run_once(), 1)
        [event] = self.events()
        mail = self.mail_of(event)
        self.assertEqual(event["summary"], "4 new mails")
        self.assertEqual([(box["address"], box["count"], [m["subject"] for m in box["messages"]]) for box in mail["mailboxes"]],
                         [("a@example.com", 2, ["A1", "A2"]), ("b@example.com", 1, ["B1"]), ("c@example.com", 1, ["C1"])])
        self.assertEqual(self.cursors(), {"fake": 4, "second": 2})

    def test_the_twenty_lines_are_for_all_mailboxes_together_but_every_mailbox_shows_its_count(self):
        second = FakeSource("second")
        arrivals = self.writer([self.source, second])
        arrivals.run_once()
        for number in range(15):
            self.source.add(address="a@example.com", account_id="ga", subject=f"A{number}")
        for number in range(15):
            second.add(address="b@example.com", account_id="gb", subject=f"B{number}")
        arrivals.run_once()
        mail = self.mail_of(self.events()[0])
        self.assertEqual((mail["count"], mail["shown"], mail["more"], mail["and_more"]), (30, 20, 10, "and 10 more"))
        self.assertEqual([(box["address"], box["count"], len(box["messages"])) for box in mail["mailboxes"]],
                         [("a@example.com", 15, 15), ("b@example.com", 15, 5)])

    def test_the_note_time_is_kept_across_a_restart(self):
        self.started()
        self.source.add()
        self.arrivals.run_once()
        self.source.add(subject="After the restart")
        restarted = self.writer([self.source])
        self.later(120)
        self.assertEqual(restarted.run_once(), 0)
        self.later(SPACING)
        self.assertEqual(restarted.run_once(), 1)

    def test_the_cursors_and_the_note_time_are_one_file_written_after_the_event(self):
        self.started()
        self.source.add()
        saved = []
        real = self.arrivals._save

        def save(state):
            saved.append((len(self.events()), json.loads(json.dumps(state))))
            real(state)
        with mock.patch.object(self.arrivals, "_save", save):
            self.arrivals.run_once()
        self.assertEqual(saved, [(1, {"cursors": {"fake": {"seq": 2, "epoch": saved[0][1]["cursors"]["fake"]["epoch"]}},
                                      "last_note_at": START})])

    def test_a_clock_set_back_does_not_hold_notes_for_ever(self):
        self.started()
        self.source.add()
        self.arrivals.run_once()
        self.source.add(subject="After the clock went back")
        self.now[0] = START - 86400
        self.assertEqual(self.arrivals.run_once(), 1)

    def test_a_note_time_that_is_not_a_number_counts_as_none_written(self):
        self.started()
        self.source.add()
        self.arrivals.run_once()
        path = self.runtime.paths.instance_root / "private" / "extensions" / "mail" / CURSOR_FILE
        for bad in ("yesterday", -5, True, None, [1]):
            data = json.loads(path.read_text())
            data["last_note_at"] = bad
            path.write_text(json.dumps(data))
            self.source.add()
            self.later(1)
            self.assertEqual(self.arrivals.run_once(), 1, bad)

    def test_the_spacing_can_be_changed_for_a_test_but_defaults_to_ten_minutes(self):
        self.assertEqual(Arrivals(self.runtime, sources=[]).spacing, 600.0)
        self.assertEqual(arrivals_module.NOTE_SPACING_SECONDS, 600.0)
        short = self.writer([self.source], spacing=30)
        self.started()
        self.source.add()
        self.assertEqual(short.run_once(), 1)
        self.source.add()
        self.later(30)
        self.assertEqual(short.run_once(), 1)


class Sources(MailArrivalsCase):
    def test_a_failing_source_leaves_the_others_and_is_named_once_per_kind_and_its_mail_goes_into_a_later_note(self):
        failing, working = FakeSource("down"), FakeSource("up")
        working.add()
        failing.add()
        arrivals = self.writer([failing, working])
        arrivals.run_once()
        working.add(subject="New")
        failing.add(subject="While down")
        failing.fail = DomainError("operation_unavailable", "The engine is not running", retryable=True)
        with self.assertLogs(arrivals_module.LOGGER, level=logging.WARNING) as logged:
            self.assertEqual(arrivals.run_once(), 1)
            self.later(SPACING)
            arrivals.run_once()
        self.assertEqual(len([line for line in logged.output if "down" in line]), 1)
        self.assertIn("operation_unavailable", logged.output[0])
        self.assertNotIn("not running", logged.output[0])
        failing.fail = None
        self.later(SPACING)
        self.assertEqual(arrivals.run_once(), 1)
        self.assertEqual(self.mail_of(self.events()[-1])["mailboxes"][0]["messages"][0]["subject"], "While down")
        self.assertNotIn("down", arrivals.problems)

    def test_the_sources_are_the_built_in_engine_and_the_selections_arrival_sources(self):
        extra = FakeSource("fastmail_engine")
        runtime = SimpleNamespace(database=self.runtime.database, paths=self.runtime.paths,
                                  selection=SimpleNamespace(mail_arrival_sources=(extra,)))
        engine = SimpleNamespace(arrivals=lambda after, limit: {"items": [], "latest": 0})
        names = [source.name for source in Arrivals(runtime, engine=engine).sources()]
        self.assertEqual(names, ["mail_engine", "fastmail_engine"])
        self.assertEqual([s.name for s in Arrivals(runtime).sources()], ["fastmail_engine"])

    def test_each_source_has_its_own_cursor(self):
        one, two = FakeSource("one"), FakeSource("two")
        one.add()
        one.add()
        two.add()
        self.writer([one, two]).run_once()
        self.assertEqual(self.cursors(), {"one": 2, "two": 1})

    def test_the_service_starts_and_stops(self):
        arrivals = Arrivals(self.runtime, sources=[self.source], interval=0.05, first_pass=0.01)
        self.assertFalse(arrivals.running())
        arrivals.start()
        self.assertTrue(arrivals.running())
        arrivals.start()
        for _ in range(100):
            if self.source.calls:
                break
            time.sleep(0.05)
        arrivals.stop()
        self.assertFalse(arrivals.running())
        self.assertGreaterEqual(len(self.source.calls), 1)


class InboxVisibility(MailArrivalsCase):
    """The path through the real inbox service: Ordubashy is told, nobody else sees the note."""

    def written(self):
        self.started()
        self.source.add(sender="Ann <ann@example.com>", subject="Lunch?")
        self.assertEqual(self.arrivals.run_once(), 1)

    def test_the_configured_ordubashy_is_listed_the_note_with_its_mail_list(self):
        self.written()
        [item] = [i for i in self.pending(self.runtime.coordinator) if i["source_type"] == SOURCE_TYPE]
        self.assertEqual((item["event_type"], item["summary"]), (EVENT_TYPE, "1 new mail"))
        self.assertEqual(item["mail"]["mailboxes"], [{"address": "me@example.com", "count": 1, "messages": [
            {"sender": "Ann <ann@example.com>", "subject": "Lunch?"}]}])
        compact = present("inbox_list", {"status": "ok", "data": {"items": [item]}})
        self.assertEqual(compact["data"]["items"][0]["mail"], item["mail"])
        self.assertNotIn("visibility_json", item)
        self.assertIsNone(item["project_id"])

    def test_nobody_else_is_listed_it(self):
        self.written()
        self.assertNotIn(SOURCE_TYPE, [i["source_type"] for i in self.pending(self.runtime.worker)])
        with self.runtime.database.read() as uow:
            row = uow.connection.execute("SELECT * FROM inbox_events WHERE source_type=?", (SOURCE_TYPE,)).fetchone()
            for ctx in (self.runtime.worker, self.runtime.owner):
                ctx = self.runtime.application.current_context(ctx, uow)
                self.assertFalse(self.inbox.event_visible(ctx, row, uow))
            deliveries = {r["agent_id"] for r in uow.connection.execute("SELECT agent_id FROM inbox_deliveries WHERE event_id=?", (row["id"],))}
        self.assertEqual(deliveries, {self.runtime.coordinator.principal_id})

    def test_a_project_context_of_ordubashy_is_not_listed_it_either(self):
        self.written()
        with self.runtime.database.read() as uow:
            row = uow.connection.execute("SELECT * FROM inbox_events WHERE source_type=?", (SOURCE_TYPE,)).fetchone()
            self.assertTrue(self.inbox.event_visible(self.runtime.application.current_context(self.runtime.coordinator, uow), row, uow))
            self.assertFalse(self.inbox.event_visible(dataclasses.replace(self.runtime.coordinator, project_id=new_id()), row, uow))

    def test_an_ordubashy_who_is_no_longer_the_configured_one_is_not_listed_it(self):
        self.written()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=?", (self.runtime.worker.principal_id,))
        self.assertEqual([i for i in self.pending(self.runtime.coordinator) if i["source_type"] == SOURCE_TYPE], [])

    def test_a_merged_note_of_two_mailboxes_is_one_listed_item(self):
        second = FakeSource("second")
        arrivals = self.writer([self.source, second])
        arrivals.run_once()
        self.source.add(address="a@example.com", account_id="ga", subject="A")
        second.add(address="b@example.com", account_id="gb", subject="B")
        self.assertEqual(arrivals.run_once(), 1)
        [item] = [i for i in self.pending(self.runtime.coordinator) if i["source_type"] == SOURCE_TYPE]
        self.assertEqual(item["summary"], "2 new mails")
        self.assertEqual([box["address"] for box in item["mail"]["mailboxes"]], ["a@example.com", "b@example.com"])


if __name__ == "__main__":
    unittest.main()
