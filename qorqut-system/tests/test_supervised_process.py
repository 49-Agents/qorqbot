"""One supervised process: its launch options, its birth, its own stop, and the lock file it holds.

The only processes read or stopped here are this interpreter and children a test started itself. Tests named
``simulated_windows`` run the Windows choices on Unix with stand-ins for the system's calls; they are not Windows runs.
"""
from __future__ import annotations

import ctypes
import errno
import importlib.util
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from qorqut_system import locks, locks_windows, processes, supervised_process as supervised
from qorqut_system.supervised_process import (BirthState, NotThisProcess, ObservationUnavailable, ProcessBirth,
                                              observe_birth, own_birth, probe_lock, read_birth, terminate_self)

WINDOWS = sys.platform == "win32"
UNIX_ONLY = unittest.skipIf(WINDOWS, "uses Unix calls, or stands in for Windows ones")
CHILD_SECONDS = 20

WAITS = 'import sys\nprint("ready", flush=True)\nsys.stdin.read()\n'

ENGINE_HOLDER = """
import sys
from engine_email import instance_lock
handle = instance_lock.acquire(sys.argv[1])
print("held", flush=True)
sys.stdin.readline()
instance_lock.release(handle)
print("released", flush=True)
sys.stdin.read()
"""

FLOCK_HOLDER = """
import fcntl, os, sys
handle = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("held", flush=True)
sys.stdin.readline()
os.close(handle)
print("released", flush=True)
sys.stdin.read()
"""

STOPS_ITSELF = """
import signal, sys
from qorqut_system.supervised_process import own_birth, terminate_self
if sys.argv[1] == "handler":
    def stop(*_):
        print("cleaned up", flush=True)
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
birth = own_birth()
print(birth.identity, flush=True)
sys.stdin.readline()
terminate_self(birth)
sys.stdin.read()
"""


class Case(unittest.TestCase):
    def child(self, script, *arguments):
        """A child of this test, ended after a bounded time whatever the test does. It gets no other setting of ours."""
        environment = {"PYTHONPATH": os.pathsep.join(part for part in sys.path if part)}
        if WINDOWS:
            environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        process = subprocess.Popen([sys.executable, "-B", "-s", "-c", script, *map(str, arguments)], text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   env=environment, **supervised.launch_options())
        guard = threading.Timer(CHILD_SECONDS, process.kill)
        guard.start()

        def close():
            guard.cancel()
            if process.poll() is None:
                process.kill()
            process.wait(timeout=CHILD_SECONDS)
            process.stdin.close()
            process.stdout.close()
        self.addCleanup(close)
        return process

    def says(self, process, expected):
        self.assertEqual(process.stdout.readline().strip(), expected)

    def says_its_birth(self, process):
        """The child read the birth this test reads for it. A failure names no identity."""
        self.assertTrue(process.stdout.readline().strip() == read_birth(process.pid).identity, "the births differ")

    def tell(self, process):
        process.stdin.write("\n")
        process.stdin.flush()

    def as_windows(self):
        patcher = patch.object(supervised, "_WINDOWS", True)
        patcher.start()
        self.addCleanup(patcher.stop)


class LaunchOptions(Case):
    @UNIX_ONLY
    def test_unix_keeps_the_callers_process_group(self):
        self.assertEqual(supervised.launch_options(), {})
        process = self.child(WAITS)
        self.says(process, "ready")
        self.assertEqual(os.getpgid(process.pid), os.getpgrp())

    @UNIX_ONLY
    def test_simulated_windows_asks_for_a_new_group_and_no_window(self):
        self.as_windows()
        self.assertEqual(supervised.launch_options(), {"creationflags": 0x00000200 | 0x08000000})
        self.assertIsNot(supervised.launch_options(), supervised.launch_options())


class Birth(Case):
    def test_this_process_is_live(self):
        birth = own_birth()
        self.assertTrue(birth == ProcessBirth(os.getpid(), processes.identity(os.getpid())), "not this process's birth")
        self.assertIs(observe_birth(birth), BirthState.LIVE)

    def test_another_birth_with_the_same_id_is_different(self):
        self.assertIs(observe_birth(ProcessBirth(os.getpid(), own_birth().identity + "0")), BirthState.DIFFERENT)

    def test_a_child_is_live_until_it_exits(self):
        process = self.child(WAITS)
        self.says(process, "ready")
        birth = read_birth(process.pid)
        self.assertIs(observe_birth(birth), BirthState.LIVE)
        process.stdin.close()
        process.wait(timeout=CHILD_SECONDS)
        self.assertIs(observe_birth(birth), BirthState.GONE)
        with self.assertRaises(ProcessLookupError):
            read_birth(process.pid)

    @UNIX_ONLY
    def test_a_child_that_ended_and_is_not_reaped_is_gone(self):
        process = self.child(WAITS)
        self.says(process, "ready")
        birth = read_birth(process.pid)
        process.stdin.close()
        self.assertTrue(processes.wait_for_exit_without_reaping(process.pid))
        self.assertTrue(processes.is_zombie(process.pid))
        self.assertIs(observe_birth(birth), BirthState.GONE)

    def test_an_unreadable_process_is_unavailable_and_not_gone(self):
        birth = own_birth()
        for problem in (PermissionError(errno.EACCES, "no"), FileNotFoundError(errno.ENOENT, "hidden"),
                        OSError("no boot identity"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "no"), IndexError()):
            for call in ("identity", "is_zombie"):
                with self.subTest(problem=type(problem).__name__, call=call), \
                        patch.object(processes, call, side_effect=problem), self.assertRaises(ObservationUnavailable):
                    observe_birth(birth)

    def test_a_process_that_changes_while_it_is_read_is_unavailable(self):
        with patch.object(processes, "identity", side_effect=["boot:1", "boot:2"]), \
                self.assertRaises(ObservationUnavailable):
            read_birth(os.getpid())

    def test_this_process_is_never_reported_gone_to_itself(self):
        with patch.object(processes, "identity", side_effect=ProcessLookupError()), \
                self.assertRaises(ObservationUnavailable):
            own_birth()

    def test_a_process_id_is_checked_and_not_converted(self):
        class Number(int):
            pass
        with patch.object(processes, "identity") as identity, patch.object(processes, "is_zombie") as zombie:
            for pid in (True, "1", 1.0, None, Number(1)):
                with self.subTest(pid=pid), self.assertRaises(TypeError):
                    read_birth(pid)
            for pid in (0, -1, 1 << 32, 1 << 64):
                with self.subTest(pid=pid), self.assertRaises(ValueError):
                    read_birth(pid)
            identity.assert_not_called()
            zombie.assert_not_called()

    def test_a_recorded_birth_is_checked(self):
        for pid, identity, problem in (("1", "boot:1", TypeError), (0, "boot:1", ValueError), (1, None, TypeError),
                                       (1, "", ValueError)):
            with self.subTest(pid=pid, identity=identity), self.assertRaises(problem):
                ProcessBirth(pid, identity)
        with self.assertRaises(TypeError):
            observe_birth(os.getpid())

    @UNIX_ONLY
    def test_process_id_limits_on_unix_and_simulated_windows(self):
        with patch.object(processes, "identity", return_value="boot:1"), \
                patch.object(processes, "is_zombie", return_value=False):
            self.assertEqual(read_birth(0x7FFFFFFF).pid, 0x7FFFFFFF)
            with self.assertRaises(ValueError):
                read_birth(0x80000000)
            self.as_windows()
            self.assertEqual(read_birth(0xFFFFFFFF).pid, 0xFFFFFFFF)
            with self.assertRaises(ValueError):
                read_birth(0x100000000)

    @UNIX_ONLY
    def test_simulated_windows_tells_gone_ended_and_unreadable_apart(self):
        birth = ProcessBirth(4321, "boot:1")
        self.as_windows()
        with patch.object(os, "getsid", side_effect=AssertionError("Windows has no such call")):
            with patch.object(processes, "identity", side_effect=ProcessLookupError()):
                self.assertIs(observe_birth(birth), BirthState.GONE)
            with patch.object(processes, "identity", return_value="boot:1"), \
                    patch.object(processes, "is_zombie", return_value=True):
                self.assertIs(observe_birth(birth), BirthState.GONE)
            with patch.object(processes, "identity", side_effect=PermissionError()), \
                    self.assertRaises(ObservationUnavailable):
                observe_birth(birth)


class TerminateSelf(Case):
    @UNIX_ONLY
    def test_a_confirmed_child_stops_through_its_own_handler(self):
        process = self.child(STOPS_ITSELF, "handler")
        self.says_its_birth(process)
        self.tell(process)
        self.says(process, "cleaned up")
        self.assertEqual(process.wait(timeout=CHILD_SECONDS), 0)

    @UNIX_ONLY
    def test_a_child_without_a_handler_is_ended_by_the_signal(self):
        process = self.child(STOPS_ITSELF, "none")
        self.says_its_birth(process)
        self.tell(process)
        self.assertEqual(process.wait(timeout=CHILD_SECONDS), -signal.SIGTERM)

    def test_nothing_is_sent_for_another_or_an_unreadable_process(self):
        birth = own_birth()
        child = self.child(WAITS)
        self.says(child, "ready")
        with patch.object(os, "kill") as kill, patch.object(signal, "raise_signal") as raise_signal:
            for other in (read_birth(child.pid), ProcessBirth(birth.pid, birth.identity + "0")):
                with self.subTest(other=other.pid == birth.pid), self.assertRaises(NotThisProcess):
                    terminate_self(other)
            with patch.object(processes, "identity", side_effect=PermissionError()), \
                    self.assertRaises(ObservationUnavailable):
                terminate_self(birth)
            with self.assertRaises(TypeError):
                terminate_self(birth.pid)
            kill.assert_not_called()
            raise_signal.assert_not_called()
        self.assertIsNone(child.poll())

    @UNIX_ONLY
    def test_simulated_windows_raises_the_signal_in_this_process(self):
        birth = own_birth()
        self.as_windows()
        with patch.object(os, "kill") as kill, patch.object(signal, "raise_signal") as raise_signal:
            terminate_self(birth)
        raise_signal.assert_called_once_with(signal.SIGTERM)
        kill.assert_not_called()


class LockCase(Case):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="qorqut-probe-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.path = self.root / "engine.sqlite3.lock"
        self.opened = []
        real = locks.open_lock

        def recording(*arguments, **options):
            handle = real(*arguments, **options)
            self.opened.append((handle, handle.descriptor))
            return handle
        patcher = patch.object(locks, "open_lock", recording)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, path=None):
        path = path or self.path
        path.write_bytes(b"content")
        return path

    def identity(self, path=None):
        found = os.stat(path or self.path)
        return found.st_dev, found.st_ino

    def probe(self):
        """Probe the lock; whatever comes of it, the file the probe opened is closed again."""
        before = len(self.opened)
        try:
            return probe_lock(self.root, self.path.name)
        finally:
            for _handle, descriptor in self.opened[before:]:
                with self.assertRaises(OSError) as closed:
                    os.fstat(descriptor)
                self.assertEqual(closed.exception.errno, errno.EBADF)

    def refused(self):
        with self.assertRaises(ObservationUnavailable) as caught:
            self.probe()
        return caught.exception

    def replace(self):
        """Rename a second file over the lock; both existed at once, so their identities differ."""
        second = self.write(self.root / "second")
        self.assertNotEqual(self.identity(second), self.identity())
        os.replace(second, self.path)


class Probe(LockCase):
    def test_a_free_lock_is_reported_with_its_file_and_left_free(self):
        self.write()
        for _ in range(2):
            found = self.probe()
            self.assertEqual((found.identity, found.free), (self.identity(), True))
        self.assertEqual(self.path.read_bytes(), b"content")

    def test_a_missing_file_is_missing_and_not_created(self):
        with self.assertRaises(FileNotFoundError):
            self.probe()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_a_name_must_be_a_plain_file_name(self):
        for name, problem in (("", ValueError), ("..", ValueError), ("a/b", ValueError), ("/a", ValueError),
                              ("a\0b", ValueError), (b"a", TypeError), (Path("a"), TypeError)):
            with self.subTest(name=name), self.assertRaises(problem):
                probe_lock(self.root, name)
        self.assertEqual(self.opened, [])


@UNIX_ONLY
class ProbeRefusals(LockCase):
    """Real files on Unix, with one system answer replaced where it cannot be caused."""

    def around_the_lock(self, *, before=None, after=None):
        """Run something just before or just after the probe's own lock call."""
        real = locks.LockFile.acquire

        def acquire(handle, **options):
            if before:
                before()
            try:
                real(handle, **options)
            finally:
                if after:
                    after()
        patcher = patch.object(locks.LockFile, "acquire", acquire)
        patcher.start()
        self.addCleanup(patcher.stop)

    def hold(self):
        held = locks.open_lock(self.root, self.path.name)
        self.addCleanup(held.close)
        held.acquire(wait=False)
        return held

    def test_a_file_replaced_while_free_is_unavailable_and_released(self):
        self.write()
        old = open(self.path, "rb")
        self.addCleanup(old.close)
        self.around_the_lock(after=self.replace)
        self.refused()
        locks.acquire(old, wait=False)

    def test_a_file_replaced_while_busy_is_unavailable(self):
        self.write()
        self.hold()
        self.assertFalse(self.probe().free)
        self.around_the_lock(after=self.replace)
        self.refused()

    def test_a_name_that_vanishes_after_the_open_is_unavailable_and_not_missing(self):
        real = locks.LockFile.verify

        def vanishing(handle):
            self.path.unlink()
            real(handle)
        self.write()
        with patch.object(locks.LockFile, "verify", vanishing):
            problem = self.refused()
        self.assertIsInstance(problem.__cause__, FileNotFoundError)

    def test_a_name_that_vanishes_while_locked_is_unavailable(self):
        for busy in (False, True):
            with self.subTest(busy=busy):
                self.write()
                if busy:
                    self.hold()
                with patch.object(locks.LockFile, "verify", side_effect=[None, FileNotFoundError()]):
                    self.assertIsInstance(self.refused().__cause__, FileNotFoundError)

    def test_a_failing_unlock_is_never_free(self):
        self.write()
        with patch.object(locks.LockFile, "release", side_effect=OSError(errno.EIO, "no")):
            self.refused()
        self.assertTrue(self.probe().free)

    def test_only_contention_is_busy(self):
        self.write()
        for number in (errno.EAGAIN, errno.EWOULDBLOCK):
            with patch.object(locks.LockFile, "acquire", side_effect=BlockingIOError(number, "held")):
                self.assertFalse(self.probe().free)
        for number in (errno.ENOLCK, errno.EACCES, errno.EIO, errno.EINPROGRESS):
            with self.subTest(number=errno.errorcode[number]), \
                    patch.object(locks.LockFile, "acquire", side_effect=OSError(number, "no")):
                self.refused()

    def test_an_open_that_would_wait_is_unavailable_and_not_busy(self):
        with patch.object(locks, "open_lock", side_effect=BlockingIOError(errno.EWOULDBLOCK, "leased")):
            self.refused()

    def test_what_is_not_a_readable_regular_file_is_unavailable(self):
        target = self.write(self.root / "target")
        self.path.symlink_to(target)
        self.refused()
        self.path.unlink()
        self.path.mkdir()
        self.refused()
        self.path.rmdir()
        os.mkfifo(self.path)
        self.refused()

    @unittest.skipIf(not WINDOWS and os.geteuid() == 0, "the superuser may open any file")
    def test_a_file_this_user_may_not_open_is_unavailable(self):
        self.write().chmod(0)
        self.assertIsInstance(self.refused().__cause__, PermissionError)


@UNIX_ONLY
class LockHeldByAChild(LockCase):
    """The probe against a lock a child of this test really holds."""

    def follows(self, holder):
        process = self.child(holder, self.path)
        self.says(process, "held")
        identity = self.identity()
        found = self.probe()
        self.assertEqual((found.identity, found.free), (identity, False))
        self.tell(process)
        self.says(process, "released")
        found = self.probe()
        self.assertEqual((found.identity, found.free), (identity, True))

    def exits(self, holder):
        process = self.child(holder, self.path)
        self.says(process, "held")
        birth = read_birth(process.pid)
        self.assertFalse(self.probe().free)
        process.kill()
        self.assertEqual(process.wait(timeout=CHILD_SECONDS), -signal.SIGKILL)
        self.assertIs(observe_birth(birth), BirthState.GONE)
        self.assertTrue(self.probe().free)
        following = self.child(holder, self.path)
        self.says(following, "held")

    def test_the_same_flock_call(self):
        self.follows(FLOCK_HOLDER)
        self.exits(FLOCK_HOLDER)

    @unittest.skipIf(importlib.util.find_spec("engine_email") is None, "the email engine is not importable here")
    def test_the_email_engines_own_lock(self):
        self.follows(ENGINE_HOLDER)
        self.exits(ENGINE_HOLDER)


class WindowsCalls:
    """Stands in for the two system calls and records the flags and the byte range each was given."""

    def __init__(self, *, taken=True, released=True):
        self.taken, self.released, self.calls = taken, released, []

    def LockFileEx(self, handle, flags, reserved, low, high, at):
        self.calls.append(("lock", handle, flags, reserved, low, high, at._obj.Offset, at._obj.OffsetHigh))
        return self.taken

    def UnlockFileEx(self, handle, reserved, low, high, at):
        self.calls.append(("unlock", handle, reserved, low, high, at._obj.Offset, at._obj.OffsetHigh))
        return self.released


@UNIX_ONLY
class SimulatedWindowsProbe(LockCase):
    def setUp(self):
        super().setUp()
        self.as_windows()
        self.write()

    def probe_with(self, calls, number=0):
        with patch.object(locks_windows, "_api", return_value=calls), \
                patch.object(locks_windows, "_stream_handle", return_value=77), \
                patch.object(ctypes, "get_last_error", return_value=number, create=True), \
                patch.object(locks.LockFile, "acquire", side_effect=AssertionError("locks another byte on Windows")):
            return self.probe()

    LOCK = ("lock", 77, 0x00000002 | 0x00000001, 0, 1, 0, 0, 0)     # exclusive, at once; one byte at offset zero
    UNLOCK = ("unlock", 77, 0, 1, 0, 0, 0)

    def test_simulated_windows_free_takes_and_releases_the_first_byte(self):
        calls = WindowsCalls()
        found = self.probe_with(calls)
        self.assertEqual((found.identity, found.free), (self.identity(), True))
        self.assertEqual(calls.calls, [self.LOCK, self.UNLOCK])

    def test_simulated_windows_lock_violation_is_busy(self):
        calls = WindowsCalls(taken=False)
        found = self.probe_with(calls, 33)
        self.assertEqual((found.identity, found.free), (self.identity(), False))
        self.assertEqual(calls.calls, [self.LOCK])

    def test_simulated_windows_other_errors_are_unavailable(self):
        for number in (5, 6, 11, 32, 997):     # 11 is EAGAIN as a Unix number, and no contention as a Windows one
            with self.subTest(number=number), self.assertRaises(ObservationUnavailable):
                self.probe_with(WindowsCalls(taken=False), number)

    def test_simulated_windows_failing_unlock_is_unavailable(self):
        calls = WindowsCalls(released=False)
        with self.assertRaises(ObservationUnavailable):
            self.probe_with(calls, 5)
        self.assertEqual(calls.calls, [self.LOCK, self.UNLOCK])

    def test_simulated_windows_replaced_file_is_unavailable_free_or_busy(self):
        for taken in (True, False):
            calls = WindowsCalls(taken=taken)
            with self.subTest(taken=taken), self.assertRaises(ObservationUnavailable), \
                    patch.object(locks.LockFile, "verify", side_effect=[None, OSError("changed")]):
                self.probe_with(calls, 33)
            self.assertEqual(calls.calls, [self.LOCK, self.UNLOCK] if taken else [self.LOCK])


if __name__ == "__main__":
    unittest.main()
