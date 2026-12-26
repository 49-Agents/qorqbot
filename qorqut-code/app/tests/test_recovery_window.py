"""Every way out of a recovery window (``RecoveryQuiescer``) with the recorded gate, and what a start finds afterwards.

A real small store, real locks and the real admission; the writers are small stand-ins whose stop a test can hold back. No
service, no agent program. The whole service has its own tests (``test_backup_window``)."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import os
import sqlite3
import threading
import time
import unittest
from unittest import mock

from qorqut.service.ownership import InstanceOwnership
from qorqut.service.recovery_settler import RecoverySettler
from qorqut.storage import maintenance_gate as gate
from qorqut_operations.contracts import ChangeSet, DomainError, PreparedChange, ResourceRef, new_id, plain, utc_now
from qorqut_operations.storage.admission import InstallationRecoveryLock, RecoveryAdmission
from qorqut_operations.storage.database import Database, could_not_write, storage_error
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.storage.recovery_gate import DatabaseMaintenanceGate
from qorqut_operations.storage.quiescence import BoundedWriter, KnownZeroWriters, QuiescenceProof, RecoveryQuiescer
from qorqut_operations.storage.sqlfunctions import install_sql_functions

from test_maintenance_gate import Case


def failed_write(code=sqlite3.SQLITE_FULL):
    """What ``Database.transaction`` raises when SQLite answers with ``code``."""
    cause = sqlite3.OperationalError("synthetic")
    cause.sqlite_errorcode = code
    error = storage_error(cause)
    error.__cause__ = cause
    return error


class Disk:
    """While ``full``, no transaction of any store begins."""

    def __init__(self, case):
        self.full, self.error, real = False, failed_write(), Database.transaction

        def transaction(*arguments, **options):
            if self.full:
                raise self.error
            return real(*arguments, **options)
        patch = mock.patch.object(Database, "transaction", transaction)
        patch.start()
        case.addCleanup(patch.stop)


class Service:
    """A service whose stop raises ``TimeoutError`` while ``slow`` is set."""

    def __init__(self, name, log):
        self.name, self.log, self.alive, self.slow, self.fails_to_start = name, log, True, False, False

    def stop(self, timeout):
        self.log.append("stop " + self.name)
        if self.slow:
            raise TimeoutError(self.name)
        self.alive = False

    def start(self):
        if self.fails_to_start:
            raise RuntimeError(self.name)
        self.log.append("start " + self.name)
        self.alive = True


class Host:
    """The host's inventory: ``answer`` is what a look raises, ``thaw_fails`` what the release raises."""

    def __init__(self):
        self.answer = self.thaw_fails = None

    def inventory_and_freeze(self, *, timeout):
        if self.answer:
            raise self.answer
        return QuiescenceProof("host", "frozen")

    def thaw(self):
        if self.thaw_fails:
            raise self.thaw_fails


class WindowCase(Case):
    def setUp(self):
        super().setUp()
        self.log = []
        self.database = self.store()
        self.lock = InstallationRecoveryLock(LockPaths.under(self.paths.locks).recovery)
        self.admission = RecoveryAdmission(installation_lock=self.lock)
        self.gate = gate.RecordedGate(self.database, self.paths)
        self.gate.window = ("nightly", new_id())
        self.host = Host()
        self.one, self.two, self.three = (Service(name, self.log) for name in ("one", "two", "three"))
        self.quiescer = RecoveryQuiescer(self.database, admission=self.admission, installation_lock=self.lock, maintenance_gate=self.gate,
                                         host_writers=self.host, background=self.bounded(self.three),
                                         signoffs=KnownZeroWriters("signoffs"), browser_writers=KnownZeroWriters("browser"))
        self.quiescer.register_writer("one", self.bounded(self.one))
        self.quiescer.register_writer("two", self.bounded(self.two))

    def bounded(self, service):
        return BoundedWriter(service, service.name, running=lambda item: item.alive)

    def window(self, timeout=5):
        """One whole window; the row and the record as a copy would find them."""
        with self.quiescer.quiesce(timeout=timeout):
            return self.row(), gate.read_record(self.paths)

    def fails(self, code="recovery_not_quiescent"):
        with self.assertRaises(DomainError) as caught:
            self.window()
        self.assertEqual(caught.exception.code, code, caught.exception)
        return caught.exception

    def alive(self):
        return [service.alive for service in (self.one, self.two, self.three)]

    def writes(self):
        try:
            with self.admission.writer():
                return True
        except DomainError as error:
            self.assertEqual(error.code, "maintenance")
            return False

    def replacement(self):
        """Another file with the same store."""
        path = self.root / "replacement"
        with contextlib.closing(sqlite3.connect(self.paths.database)) as connection:
            connection.execute("VACUUM INTO ?", (str(path),))
        return path

    def assert_saved_open(self):
        self.assertIsNone(self.row())
        self.assertIsNone(gate.read_record(self.paths))

    def assert_back(self):
        self.assert_saved_open()
        self.assertEqual((self.alive(), self.writes(), self.quiescer.paused), ([True] * 3, True, None))
        self.window()                                               # and the next window works


class GoodWindow(WindowCase):
    def test_the_record_names_the_backup_and_is_complete_before_the_copy(self):
        row, record = self.window()
        self.assertEqual((row["state"], gate.known_reason(row)), ("closed", "backup"))
        self.assertEqual((record["phase"], record["closed_by"], record["backup_id"]), ("established", *self.gate.window))
        self.assertTrue(gate.fits(record, row))
        self.assert_back()

    def test_the_row_is_exactly_as_before(self):
        self.close("a note", state="open")
        row, record = self.window()
        self.assertEqual((row["revision"], record["previous"]), (2, {"state": "open", "message": "a note"}))
        after = self.row()
        self.assertEqual((after["state"], after["message"], after["revision"]), ("open", "a note", 3))
        self.assertIsNone(gate.read_record(self.paths))

    def test_a_gate_closed_by_something_else_stays_as_it_is_and_gets_no_record(self):
        before = self.close("Something else")
        row, record = self.window()
        self.assertEqual((row, record, self.row()), (before, None, before))


class NothingCopied(WindowCase):
    def test_a_window_whose_copy_fails(self):
        with self.assertRaisesRegex(ValueError, "copy"), self.quiescer.quiesce(timeout=5):
            raise ValueError("copy")
        self.assert_back()

    def test_a_session_found_after_the_boundary_was_closed(self):
        self.host.answer = DomainError("recovery_not_quiescent", "open", details={"open_session": "agent"})
        self.fails()
        self.host.answer = None
        self.assert_back()

    def test_a_look_that_takes_too_long(self):
        self.host.answer = TimeoutError("inventory")
        self.fails()
        self.host.answer = None
        self.assert_back()

    def test_an_open_claim(self):
        with mock.patch.object(self.quiescer, "_require_clear_claims", side_effect=DomainError("recovery_not_quiescent", "claimed")):
            self.fails()
        self.assert_back()

    def test_the_owner_is_told_only_of_a_claim_that_nothing_takes_up_again(self):
        half = "An earlier change is only half finished, so no backup can be made."
        told, stays = {"owner_message": half + " Restart Qorqbot to clear this."}, {"owner_message": half}
        # A message or a mail is queued as a record in ``jobs``.
        inside, outside, queued = (ChangeSet("notes_create", 1, new_id(), "global", {}, {}, (),
                                             (PreparedChange(kind, ResourceRef(table, new_id()), "insert", {}),), {})
                                   for kind, table in (("record", "documents"), ("job", "documents"), ("record", "jobs")))
        now, retried, final = utc_now(), '{"retryable": true}', '{"retryable": false}'
        cases = [("applying", None, None, None), ("prepared", None, None, None), ("failed", retried, None, None),
                 ("failed", final, None, told), ("failed", None, None, told), ("conflicted", retried, None, told),
                 # A change of a signoff is taken up while the signoff is approved, whatever its receipt says.
                 ("failed", final, "approved", None), ("failed", retried, "failed", told), ("conflicted", final, "conflicted", told)]
        # No start takes up a change with an effect outside, or one whose plan cannot be read.
        cases = [(*case, (inside.canonical, inside.payload_hash)) for case in cases] + [
            ("failed", retried, "failed", stays, (outside.canonical, outside.payload_hash)),
            ("failed", retried, "failed", stays, (queued.canonical, queued.payload_hash)),
            ("failed", final, None, told, (queued.canonical, queued.payload_hash)), ("failed", final, None, stays, (b"\0", "h"))]
        for state, error, signoff, details, plan in cases:
            with self.subTest(state=state, error=error, signoff=signoff):
                self.execute("DELETE FROM resource_claims")
                with contextlib.closing(sqlite3.connect(self.paths.database)) as connection:
                    connection.execute("PRAGMA foreign_keys=OFF")
                    install_sql_functions(connection)     # the triggers of signoffs call them
                    identity, about = new_id(), new_id() if signoff else None
                    if signoff:
                        self.signoff(connection, about, signoff)
                    connection.execute(
                        "INSERT INTO apply_receipts (id,principal_id,target_namespace,operation_name,payload_hash,change_set,signoff_id,"
                        "state,error_json,created_at,updated_at) VALUES (?,'p','global','notes_create',?,?,?,?,?,?,?)",
                        (identity, plan[1], plan[0], about, state, error, now, now))
                    connection.execute("INSERT INTO resource_claims VALUES ('global','note',?,?,?)", (identity, identity, now))
                    connection.commit()
                self.assertEqual(plain(self.fails().details), details)
                self.assert_back_but_for_the_claim()

    def assert_back_but_for_the_claim(self):
        self.assert_saved_open()
        self.assertEqual((self.alive(), self.writes(), self.quiescer.paused), ([True] * 3, True, None))

    def signoff(self, connection, identity, state):
        """A row with what the table insists on."""
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(signoffs)")}
        values = {"id": identity, "state": state, "category": "internal_change",
                  "updated_sequence": connection.execute("SELECT COALESCE(MAX(updated_sequence),0)+1 FROM signoffs").fetchone()[0]}
        for name, (_, _, kind, needed, default, _) in columns.items():
            if needed and default is None and name not in values:
                values[name] = 1 if kind == "INTEGER" else b"" if kind == "BLOB" else "{}" if name.endswith("_json") else utc_now()
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(f"INSERT INTO signoffs ({','.join(values)}) VALUES ({','.join('?' * len(values))})", list(values.values()))

    def test_a_busy_installation_lock(self):
        with InstallationRecoveryLock(self.lock.path).shared(timeout=0):
            with self.assertRaises(DomainError):
                self.window(timeout=1)
            self.assert_saved_open()
            self.assertEqual((self.alive(), self.quiescer.paused), ([True] * 3, None))
        self.assert_back()

    def test_a_record_that_cannot_be_written(self):
        with mock.patch.object(gate, "write_record", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.window()
        self.assert_back()

    def test_a_store_that_cannot_be_read_right_after_the_gate_closed(self):
        real, closed = DatabaseMaintenanceGate.close, []

        def close(this):
            closed.append(real(this))
            return closed[-1]
        read = self.database.read

        def refuse(*arguments, **options):
            if closed and not self.host.answer:
                self.host.answer = DomainError("busy", "synthetic", retryable=True)     # the window ends at its next step
                raise DomainError("busy", "synthetic", retryable=True)
            return read(*arguments, **options)
        with mock.patch.object(DatabaseMaintenanceGate, "close", close), mock.patch.object(self.database, "read", refuse):
            self.fails("busy")
        self.host.answer = None
        self.assertEqual(len(closed), 1)
        self.assert_back()

    def test_a_class_that_is_no_longer_empty(self):
        self.quiescer.browser_writers = KnownZeroWriters("browser", verify=lambda: False)
        self.fails()
        self.quiescer.browser_writers = KnownZeroWriters("browser")
        self.assert_back()


class NotProvedStopped(WindowCase):
    def test_a_slow_service_locks_nothing_and_everything_comes_back_when_it_has_stopped(self):
        self.two.slow = True
        self.fails()
        self.assert_saved_open()
        self.assertEqual((self.alive(), self.writes()), ([False, True, True], False))
        self.assertEqual((self.quiescer.paused, self.quiescer.paused_by), ("waiting", "two"))
        self.assertIn("in progress", self.fails().message)         # no second window beneath it
        for _ in range(3):
            self.assertFalse(self.quiescer.settle())
        self.assertEqual((self.alive(), self.writes()), ([False, True, True], False))
        self.two.slow, self.log[:] = False, []
        self.assertTrue(self.quiescer.settle())
        self.assertEqual(self.log, ["stop two", "start two", "start one"])
        self.assertTrue(self.quiescer.settle())                     # nothing is left to do
        self.assert_back()

    def test_any_failed_stop_counts_as_not_stopped(self):
        with mock.patch.object(self.two, "stop", side_effect=RuntimeError("broken")), self.assertRaises(RuntimeError):
            self.window()
        self.assertEqual((self.quiescer.paused, self.writes()), ("waiting", False))
        self.assert_saved_open()
        self.assertTrue(self.quiescer.settle())
        self.assert_back()

    def test_a_write_that_does_not_end(self):
        entered, leave = threading.Event(), threading.Event()

        def write():
            with self.admission.writer():
                entered.set()
                leave.wait(30)
        # Without the shared lock of a real writer unit, so the window gets as far as waiting for the unit itself.
        self.admission.installation_lock = None
        thread = threading.Thread(target=write)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(leave.set)
        self.assertTrue(entered.wait(10))
        with self.assertRaises(DomainError):
            self.window(timeout=1)
        self.assert_saved_open()
        self.assertEqual((self.quiescer.paused_by, self.alive(), self.quiescer.settle()), ("write admission", [False] * 3, False))
        leave.set()
        thread.join(10)
        self.assertTrue(self.quiescer.settle())
        self.admission.installation_lock = self.lock
        self.assert_back()

    def test_a_frozen_writer_that_cannot_be_released(self):
        self.host.thaw_fails = OSError("thaw")
        with self.assertRaises(OSError):
            self.window()
        self.assert_saved_open()
        self.assertEqual((self.writes(), self.quiescer.settle()), (False, False))
        self.host.thaw_fails = None
        self.assertTrue(self.quiescer.settle())
        self.assert_back()


class NotStartedAgain(WindowCase):
    def test_the_saved_gate_is_open_and_the_service_is_named(self):
        self.two.fails_to_start = True
        with self.assertRaises(RuntimeError):
            self.window()
        self.assert_saved_open()
        self.assertEqual((self.writes(), self.quiescer.paused, self.quiescer.paused_by), (False, "not_started", "two"))
        self.two.fails_to_start = False
        self.window()                                               # a later window brings it back, as before
        self.assert_back()

    def test_the_same_after_a_slow_service(self):
        self.three.slow = True
        self.fails()
        self.three.slow, self.one.fails_to_start = False, True
        self.assertTrue(self.quiescer.settle())
        self.assert_saved_open()
        self.assertEqual((self.writes(), self.quiescer.paused, self.quiescer.paused_by), (False, "not_started", "one"))

    def test_whatever_a_start_raises_the_saved_gate_is_opened(self):
        real = self.two.start
        for error in (ValueError("synthetic"), KeyError("synthetic"), sqlite3.OperationalError("synthetic")):
            with self.subTest(error=error), mock.patch.object(self.two, "start", side_effect=error):
                with self.assertRaises(type(error)):
                    self.window()
                self.assert_saved_open()
                self.assertEqual((self.writes(), self.quiescer.paused, self.quiescer.paused_by), (False, "not_started", "two"))
        self.assertEqual(self.two.start, real)
        self.window()
        self.assert_back()

    def test_a_later_window_that_never_reaches_it_does_not_forget_it(self):
        """``three`` drains last: the second window ends at ``one``, before it asks the two that are down."""
        self.two.fails_to_start = True
        with self.assertRaises(RuntimeError):
            self.window()
        self.assertEqual(self.alive(), [False, False, True])
        self.one.slow = True
        self.fails()
        self.assertEqual(self.quiescer.paused, "waiting")
        self.one.slow = False
        self.assertTrue(self.quiescer.settle())
        self.assertEqual((self.writes(), self.quiescer.paused, self.quiescer.paused_by), (False, "not_started", "two"))
        self.two.fails_to_start = False
        self.one.slow = True
        self.fails()
        self.one.slow = False
        self.assertTrue(self.quiescer.settle())
        self.assertEqual((self.alive(), self.writes(), self.quiescer.paused), ([True] * 3, True, None))
        self.assert_back()


class ClosingThatFails(WindowCase):
    """An error at any step of the closing: the saved gate and the admission in memory never say different things afterwards."""

    ERRORS = (DomainError("busy", "synthetic", retryable=True), failed_write(), OSError(28, "synthetic"), RuntimeError("synthetic"),
              KeyboardInterrupt())

    def closes_with(self, error, place):
        """A window whose closing ends with ``error`` at ``place``."""
        real_close, real_transaction, spent = DatabaseMaintenanceGate.close, Database.transaction, []

        def close(this):
            closure = real_close(this)
            if place == "after the save" and not spent:
                spent.append(True)
                raise error
            return closure

        @contextlib.contextmanager
        def transaction(*arguments, **options):
            with real_transaction(*arguments, **options) as uow:
                yield uow
                if place == "before the save" and not spent:
                    spent.append(self.seen(uow))
                    raise error
        with mock.patch.object(DatabaseMaintenanceGate, "close", close), mock.patch.object(Database, "transaction", transaction), \
                self.assertRaises(type(error)) as caught:
            self.window()
        self.assertEqual(len(spent), 1)
        self.assertIs(caught.exception, error)

    @staticmethod
    def seen(uow):
        row = uow.repository("maintenance_state").get("service")
        assert row["state"] == "closed", row                        # the error comes when the closing is written and not yet saved
        return row

    def test_both_are_open_again_after_any_error(self):
        for place in ("before the save", "after the save"):
            for error in self.ERRORS:
                with self.subTest(place=place, error=repr(error)):
                    self.closes_with(error, place)
                    self.assert_back()

    def test_the_row_of_before_is_there_again(self):
        self.close("a note", state="open")
        for place in ("before the save", "after the save"):
            with self.subTest(place):
                self.closes_with(OSError("synthetic"), place)
                row = self.row()
                self.assertEqual((row["state"], row["message"], self.writes(), self.quiescer.paused), ("open", "a note", True, None))
                self.assertIsNone(gate.read_record(self.paths))

    def test_a_disk_that_is_full_when_it_is_undone_keeps_both_closed_until_there_is_room(self):
        disk, real = Disk(self), DatabaseMaintenanceGate.close

        def close(this):
            real(this)
            disk.full = True
            raise disk.error
        with mock.patch.object(DatabaseMaintenanceGate, "close", close):
            self.fails("storage_error")
        self.assertEqual((self.quiescer.paused, self.writes(), self.row()["state"]), ("unwritable", False, "closed"))
        self.assertFalse(self.quiescer.settle())
        disk.full = False
        self.assertTrue(self.quiescer.settle())
        self.assert_back()

    def test_the_same_when_the_closing_was_never_saved(self):
        disk, real = Disk(self), Database.transaction

        @contextlib.contextmanager
        def transaction(*arguments, **options):
            with real(*arguments, **options) as uow:
                yield uow
                disk.full = True
                raise disk.error
        with mock.patch.object(Database, "transaction", transaction):
            self.fails("storage_error")
        self.assertIsNone(self.row())
        disk.full = False
        self.assertTrue(self.quiescer.settle())
        self.assert_back()

    def test_a_gate_that_somebody_else_closed_is_not_opened(self):
        self.close("Something else")
        before = self.row()
        real = DatabaseMaintenanceGate.close

        def close(this):
            real(this)
            raise OSError("synthetic")
        with mock.patch.object(DatabaseMaintenanceGate, "close", close), self.assertRaises(OSError):
            self.window()
        self.assertEqual(self.row(), before)

    def test_an_earlier_closing_is_not_taken_for_this_one(self):
        self.window()
        self.assertIsNotNone(self.gate.begun)
        with mock.patch.object(Database, "transaction", side_effect=failed_write()):
            self.fails("storage_error")
        self.assertIsNone(self.gate.begun)
        self.assert_back()


class DiskTakesNoWrite(WindowCase):
    """The copy is over and the saved gate cannot be opened, because the store cannot be written."""

    def setUp(self):
        super().setUp()
        self.disk = Disk(self)

    def fill(self, error=None):
        """A window during which the disk gets full; what leaving it raises."""
        self.disk.error = error or self.disk.error
        with self.assertRaises(DomainError) as caught, self.quiescer.quiesce(timeout=5):
            self.disk.full = True
        return caught.exception

    def assert_paused(self, reason, services=True):
        self.assertEqual((self.quiescer.paused, self.quiescer.paused_by, self.writes(), self.row()["state"], self.alive()),
                         (reason, None, False, "closed", [services] * 3))

    def test_it_opens_by_itself_once_there_is_room(self):
        self.assertIs(self.fill(), self.disk.error)
        self.assert_paused("unwritable")
        self.assertFalse(self.quiescer.settle())
        self.assertTrue(self.fails().retryable)                     # no second window meanwhile
        self.assert_paused("unwritable")
        self.assertEqual(gate.read_record(self.paths)["phase"], "established")
        self.disk.full = False
        self.assertTrue(self.quiescer.settle())
        self.assert_back()

    def test_the_settler_does_it(self):
        settler = RecoverySettler(self.quiescer, interval=0.02).start()
        self.addCleanup(settler.stop)
        self.fill()
        threading.Event().wait(0.2)
        self.assert_paused("unwritable")
        self.disk.full = False
        for _ in range(500):
            if self.quiescer.paused is None:
                break
            threading.Event().wait(0.02)
        self.assert_back()

    def test_another_cause_is_not_tried_again(self):
        self.fill(failed_write(sqlite3.SQLITE_CORRUPT))
        self.disk.full = False
        self.assertTrue(self.quiescer.settle())
        self.assert_paused("closed")
        self.assertIn("restarted", self.fails().message)

    def test_an_error_of_any_other_kind_at_the_opening_is_told_as_well(self):
        with mock.patch.object(self.gate, "restore", side_effect=RuntimeError("synthetic")), self.assertRaises(RuntimeError):
            self.window()
        self.assert_paused("closed")

    def test_a_gate_that_somebody_else_changed_meanwhile_stays_as_it_is(self):
        self.fill()
        self.disk.full = False
        self.execute("UPDATE maintenance_state SET revision=revision+1, message='Something else'")
        before = self.row()
        self.assertTrue(self.quiescer.settle())
        self.assert_paused("closed")
        self.assertEqual(self.row(), before)

    def test_a_database_replaced_meanwhile_stays_as_it_is(self):
        replacement = self.replacement()
        self.fill()
        self.disk.full = False
        os.replace(replacement, self.paths.database)
        for side in ("-wal", "-shm"):
            self.paths.database.with_name(self.paths.database.name + side).unlink(missing_ok=True)
        self.assertTrue(self.quiescer.settle())
        self.assertEqual((self.quiescer.paused, self.writes(), self.row()), ("replaced", False, None))

    def test_with_a_part_that_is_not_released_yet(self):
        """First the proof is missing and then the room; only then is everything back."""
        self.host.thaw_fails = OSError("thaw")
        with self.assertRaises(OSError), self.quiescer.quiesce(timeout=5):
            self.disk.full = True
        self.assertEqual((self.quiescer.paused, self.quiescer.paused_by, self.quiescer.settle()), ("waiting", "Host", False))
        self.host.thaw_fails = None
        self.assertFalse(self.quiescer.settle())
        self.assert_paused("unwritable")
        self.disk.full = False
        self.assertTrue(self.quiescer.settle())
        self.assert_back()

    def test_a_part_that_is_not_released_never_hides_a_gate_that_stays_closed(self):
        self.disk.error, self.host.thaw_fails = failed_write(sqlite3.SQLITE_CORRUPT), OSError("thaw")
        with self.assertRaises(OSError), self.quiescer.quiesce(timeout=5):
            self.disk.full = True
        self.host.thaw_fails = None
        self.assertTrue(self.quiescer.settle())
        self.assert_paused("closed")

    def test_the_error_of_the_copy_is_the_one_that_is_told(self):
        with self.assertLogs("qorqut_operations", "WARNING") as logged:
            with self.assertRaises(ValueError), self.quiescer.quiesce(timeout=5):
                self.disk.full = True
                raise ValueError("copy")
        self.assertIn("could not be left cleanly", logged.output[-1])
        self.assert_paused("unwritable")

    def test_a_stop_ends_it_and_the_next_start_opens_the_gate_once_there_is_room(self):
        self.fill()
        self.assertFalse(self.quiescer.settle(cancelled=lambda: True))
        ownership = InstanceOwnership(self.paths).acquire()
        self.addCleanup(ownership.release)
        before = self.state()
        with self.assertRaises(DomainError) as caught:
            gate.reopen_after_cut_off(self.paths, self.store(), ownership)
        self.assertEqual((caught.exception, self.state()), (self.disk.error, before))
        self.disk.full = False
        self.assertIsNotNone(gate.reopen_after_cut_off(self.paths, self.store(), ownership))
        self.assert_saved_open()

    def test_a_connection_that_cannot_be_opened_is_a_failure_of_the_store(self):
        """With no open connection left, the unit has to open one, and SQLite's own error must not reach a caller."""
        cause = sqlite3.OperationalError("synthetic")
        cause.sqlite_errorcode = sqlite3.SQLITE_FULL
        for unit in (self.database.read, self.database.transaction):
            while self.database._pool:
                self.database._pool.pop().close()
            with mock.patch.object(Database, "_connect", side_effect=cause), self.assertRaises(DomainError) as caught:
                with unit():
                    pass
            self.assertTrue(could_not_write(caught.exception))
            with unit():                                            # and the next writer gets its turn
                pass

    def test_only_a_write_the_disk_did_not_take_is_called_that(self):
        for code in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR_WRITE, sqlite3.SQLITE_IOERR_FSYNC, sqlite3.SQLITE_IOERR_SHMSIZE):
            self.assertTrue(could_not_write(failed_write(code)), code)
        for code in (sqlite3.SQLITE_IOERR_READ, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN):
            self.assertFalse(could_not_write(failed_write(code)), code)
        for error in (None, OSError(28, "synthetic"), DomainError("storage_error", "without a cause")):
            self.assertFalse(could_not_write(error), error)


class ReplacedDatabase(WindowCase):
    def test_this_process_never_writes_again_and_leaves_the_new_file_alone(self):
        replacement = self.replacement()
        with self.assertRaises(DomainError), self.quiescer.quiesce(timeout=5):
            os.replace(replacement, self.paths.database)
            for side in ("-wal", "-shm"):
                self.paths.database.with_name(self.paths.database.name + side).unlink(missing_ok=True)
        self.assertEqual((self.quiescer.paused, self.writes(), self.row()), ("replaced", False, None))
        self.assertIn("restarted", self.fails().message)


class ReplacedBeforeTheWindow(WindowCase):
    """The store is served (``enable_wal``), as after a start, and holds one change that the replacement does not have."""
    def setUp(self):
        super().setUp()
        self.database.enable_wal()
        self.older = self.replacement()
        with self.database.transaction() as uow:
            uow.connection.execute("INSERT INTO change_sequences(name,value) VALUES('served',1)")

    def replace(self):
        for side in ("", "-wal", "-shm"):
            path = self.paths.database.with_name(self.paths.database.name + side)
            if path.exists():
                os.replace(path, self.root / ("aside" + side))
        os.replace(self.older, self.paths.database)

    def served(self):
        with self.database.read() as uow:
            return uow.connection.execute("SELECT 1 FROM change_sequences WHERE name='served'").fetchone() is not None

    def test_nothing_is_copied_and_changes_are_refused_while_the_served_file_can_be_read(self):
        self.replace()
        before = self.paths.database.read_bytes()
        self.assertIn("was replaced", self.fails("database_replaced").message)
        self.assertEqual((self.quiescer.paused, self.writes(), self.alive()), ("replaced", False, [False] * 3))
        self.assertIsNone(gate.read_record(self.paths))
        with ThreadPoolExecutor(10) as pool:                        # more readers than open connections
            self.assertEqual(list(pool.map(lambda _number: self.served(), range(40))), [True] * 40)
        self.assertIn("restarted", self.fails().message)
        self.assertEqual(self.paths.database.read_bytes(), before)

    def test_no_connection_is_opened_to_the_other_file(self):
        self.replace()
        self.database.busy_timeout = 0.2
        began = time.monotonic()

        def ask(_number):
            with self.assertRaises(DomainError) as caught:
                self.served()
            return caught.exception
        with self.database.read(), ThreadPoolExecutor(10) as pool:  # the one open connection is in use
            refusals = list(pool.map(ask, range(10)))
        self.assertLess(time.monotonic() - began, 5)                # a clear refusal, and nobody waits for ever
        self.assertEqual({error.code for error in refusals}, {"storage_error"})
        self.assertFalse(any(map(could_not_write, refusals)))       # so it never reads as a full disk
        self.assertTrue(self.served())

    def test_a_service_that_does_not_stop_changes_nothing_about_it(self):
        self.one.slow = True
        self.replace()
        self.fails("database_replaced")
        self.assertEqual((self.quiescer.paused, self.writes(), self.alive()), ("replaced", False, [True, False, False]))

    def test_an_earlier_window_that_still_waits_goes_first(self):
        self.one.slow = True
        self.fails()
        self.replace()
        self.assertTrue(self.fails().retryable)
        self.assertEqual(self.quiescer.paused, "waiting")
        self.one.slow = False
        self.assertTrue(self.quiescer.settle())
        self.fails("database_replaced")
        self.assertEqual(self.quiescer.paused, "replaced")

    def test_the_same_file_is_never_taken_for_another_one(self):
        for statement in ("PRAGMA wal_checkpoint(TRUNCATE)", "VACUUM", "PRAGMA wal_checkpoint(RESTART)"):
            with self.subTest(statement):
                self.execute(statement)
                self.assert_back()
        while self.database._pool:                                  # the -wal file goes with the last connection and comes back
            self.database._pool.pop().close()
        self.assertFalse(self.paths.database.with_name(self.paths.database.name + "-wal").exists())
        for number in range(300):
            with self.database.transaction() as uow:
                uow.connection.execute("INSERT INTO change_sequences(name,value) VALUES(?,1)", (f"many {number}",))
        self.assert_back()


class Settler(WindowCase):
    def settler(self):
        settler = RecoverySettler(self.quiescer, interval=0.02)
        self.addCleanup(settler.stop)
        return settler.start()

    def wait(self, probe):
        for _ in range(500):
            if probe():
                return
            threading.Event().wait(0.02)
        self.fail("not within 10 s")

    def test_it_brings_everything_back_by_itself(self):
        self.settler()
        self.two.slow = True
        with self.assertRaises(DomainError):
            self.window()
        self.wait(lambda: self.log.count("stop two") >= 4)
        self.assertFalse(self.writes())
        self.two.slow = False
        self.wait(lambda: self.quiescer.paused is None)
        self.assert_back()

    def test_a_stop_that_has_begun_ends_it_while_the_service_still_runs(self):
        settler = self.settler()
        self.two.slow = True
        with self.assertRaises(DomainError):
            self.window()
        self.admission.begin_shutdown()
        settler.stop()
        self.two.slow = False
        threading.Event().wait(0.1)
        self.assertEqual((self.one.alive, self.writes()), (False, False))

    def test_a_stop_at_the_moment_the_proof_comes(self):
        self.two.slow = True
        with self.assertRaises(DomainError):
            self.window()
        self.two.slow, self.log[:] = False, []
        self.assertFalse(self.quiescer.settle(cancelled=lambda: "stop two" in self.log))
        self.assertEqual((self.log, self.writes()), (["stop two"], False))

    def test_a_stop_between_two_services(self):
        """The service that is just being started is finished; the one after it stays stopped, and the stop waits for it."""
        settler, inside, go = self.settler(), threading.Event(), threading.Event()
        self.addCleanup(go.set)
        real = self.two.start

        def start():
            inside.set()
            go.wait(30)
            real()
        self.two.slow = True
        with self.assertRaises(DomainError):
            self.window()
        with mock.patch.object(self.two, "start", start):
            self.two.slow = False
            self.assertTrue(inside.wait(10))
            self.admission.begin_shutdown()
            with self.assertRaises(TimeoutError):
                settler.stop(timeout=0.1)                           # not proved ended: the stop touches nothing below it
            go.set()
            settler.stop(timeout=10)
        self.assertEqual((self.two.alive, self.one.alive, self.writes()), (True, False, False))


class StartAfterCutOff(WindowCase):
    def start(self):
        ownership = InstanceOwnership(self.paths).acquire()
        try:
            return gate.reopen_after_cut_off(self.paths, self.store(), ownership)
        finally:
            ownership.release()

    def cut_off(self):
        """A process that ended inside its window: the closed row and the record stay."""
        self.gate.established(self.gate.close())
        return self.row(), gate.read_record(self.paths)

    def test_it_opens_a_cut_off_backup_and_says_which(self):
        _, record = self.cut_off()
        with self.assertLogs("qorqut.storage.maintenance_gate", "WARNING") as logged:
            self.assertEqual(self.start(), record)
        self.assertIn("cut off", logged.output[0])
        self.assert_saved_open()

    def test_it_opens_one_that_ended_before_the_window_was_complete(self):
        self.gate.close()
        self.assertEqual(gate.read_record(self.paths)["phase"], "closing")
        self.assertIsNotNone(self.start())
        self.assert_saved_open()

    def test_it_removes_a_record_that_an_open_row_no_longer_needs(self):
        self.cut_off()
        self.execute("DELETE FROM maintenance_state")
        self.assertIsNone(self.start())
        self.assert_saved_open()

    def test_it_leaves_every_other_closure(self):
        def same():
            before = self.state()
            self.assertIsNone(self.start())
            self.assertEqual(self.state(), before)
        self.close()
        same()                                                      # an older version's closure, without a record
        self.close(gate.REHEARSAL_MESSAGE)
        same()
        gate.record_finished_restore(self.paths, backup_id=new_id(), original_root=self.paths.operations, parts=[])
        same()                                                      # a finished restore is the owner's to open
        self.close("Something else")
        same()

    def test_a_record_that_does_not_fit_refuses_the_start_with_its_reason(self):
        self.cut_off()
        self.execute("UPDATE maintenance_state SET updated_at='2026-01-01T00:00:00.000000Z'")
        before = self.state()
        with self.assertRaises(DomainError) as caught:
            self.start()
        self.assertEqual((caught.exception.code, self.state()), ("gate_record_mismatch", before))


if __name__ == "__main__":
    unittest.main()
