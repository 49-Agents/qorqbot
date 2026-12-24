"""The engine must start on Windows too (no module-level ``fcntl``), take its single-instance lock through one helper, and
keep ``python -m engine_email`` working, now also without a Fastmail credential. The Windows branch is exercised with a
stand-in ``msvcrt``; the real start is a child process on a loopback port that never talks to any provider."""
import ast
import os
import signal
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from engine_email import instance_lock

ENGINE = Path(__file__).resolve().parents[1]
PACKAGE = ENGINE / "engine_email"
ADMIN = "a" * 40


class FakeMsvcrt:
    LK_NBLCK, LK_UNLCK = 2, 0

    def __init__(self, held=False):
        self.held, self.calls = held, []

    def locking(self, handle, mode, nbytes):
        self.calls.append((mode, nbytes, os.lseek(handle, 0, os.SEEK_CUR)))
        if self.held and mode == self.LK_NBLCK:
            raise OSError(13, "locked by another process")


class InstanceLockTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "engine.sqlite3.lock")

    def test_a_second_holder_is_refused_until_the_first_lets_go(self):
        first = instance_lock.acquire(self.path)
        with self.assertRaises(OSError):
            instance_lock.acquire(self.path)
        instance_lock.release(first)
        instance_lock.release(instance_lock.acquire(self.path))

    @unittest.skipIf(os.name == "nt", "the lock file mode is a Unix notion")
    def test_the_lock_file_is_private(self):
        handle = instance_lock.acquire(self.path)
        self.addCleanup(instance_lock.release, handle)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_windows_branch_locks_the_first_byte_without_blocking_and_unlocks(self):
        stand_in = FakeMsvcrt()
        with patch.object(instance_lock, "fcntl", None), patch.object(instance_lock, "msvcrt", stand_in):
            handle = instance_lock.acquire(self.path)
            os.lseek(handle, 7, os.SEEK_SET)  # a moved position must not move the locked region
            instance_lock.release(handle)
        self.assertEqual(stand_in.calls, [(2, 1, 0), (0, 1, 0)])
        with self.assertRaises(OSError):
            os.fstat(handle)  # closed

    def test_windows_branch_refusal_closes_the_descriptor_and_raises_oserror(self):
        opened = []
        real_open = os.open
        def tracking_open(*args, **kwargs):
            opened.append(real_open(*args, **kwargs))
            return opened[-1]
        with patch.object(instance_lock, "fcntl", None), patch.object(instance_lock, "msvcrt", FakeMsvcrt(held=True)), \
                patch.object(instance_lock.os, "open", tracking_open):
            with self.assertRaises(OSError):
                instance_lock.acquire(self.path)
        with self.assertRaises(OSError):
            os.fstat(opened[0])

    def test_a_platform_with_neither_module_refuses_rather_than_running_unlocked(self):
        with patch.object(instance_lock, "fcntl", None), patch.object(instance_lock, "msvcrt", None):
            with self.assertRaises(OSError):
                instance_lock.acquire(self.path)


class ImportTests(unittest.TestCase):
    def test_no_engine_module_imports_fcntl_at_module_level_except_the_lock_helper_and_outlook(self):
        offenders = []
        for path in sorted(PACKAGE.glob("*.py")):
            for node in ast.parse(path.read_text()).body:
                names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else (
                    [node.module] if isinstance(node, ast.ImportFrom) else [])
                if "fcntl" in names:
                    offenders.append(path.name)
        # outlook_web is Unix-only by design and is imported only when Outlook is configured (service.py, lazily).
        self.assertEqual(offenders, ["outlook_web.py"])
        self.assertIn("try:\n    import fcntl", (PACKAGE / "instance_lock.py").read_text())

    def test_the_engine_imports_with_fcntl_unavailable_and_without_outlook_or_gmail(self):
        code = ("import sys\nsys.modules['fcntl'] = None\nsys.path.insert(0, sys.argv[1])\n"
            "import engine_email.__main__, engine_email.http, engine_email.service, engine_email.accounts\n"
            "assert 'engine_email.outlook_web' not in sys.modules, 'outlook loaded at start'\n"
            "assert 'engine_email.gmail' not in sys.modules, 'gmail loaded before an account exists'\n"
            "import engine_email.instance_lock as lock\nassert lock.fcntl is None\nprint('imported')\n")
        done = subprocess.run([sys.executable, "-B", "-c", code, str(ENGINE)], capture_output=True, text=True, timeout=45)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "imported"), done.stderr[-2000:])


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def child_environment(parent, database, port):
    env = {"PATH": parent.get("PATH", ""), "PYTHONPATH": str(ENGINE), "EMAIL_HOST": "127.0.0.1",
        "EMAIL_DATABASE": database, "EMAIL_READ_TOKEN": "r" * 40, "EMAIL_SEND_TOKEN": "s" * 40,
        "EMAIL_ADMIN_TOKEN": ADMIN, "EMAIL_PORT": str(port)}
    if "SYSTEMROOT" in parent:
        env["SYSTEMROOT"] = parent["SYSTEMROOT"]
    return env


class ChildEnvironmentTests(unittest.TestCase):
    def test_only_path_and_optional_systemroot_are_inherited(self):
        parent = {"PATH": "test-bin", "PYTHONPATH": "ignored", "HOME": "ignored", "EMAIL_HOST": "ignored"}
        keys = {"PATH", "PYTHONPATH", "EMAIL_HOST", "EMAIL_PORT", "EMAIL_DATABASE",
            "EMAIL_READ_TOKEN", "EMAIL_SEND_TOKEN", "EMAIL_ADMIN_TOKEN"}
        for extra in ({}, {"SYSTEMROOT": r"C:\Test Windows"}):
            with self.subTest(systemroot=bool(extra)):
                env = child_environment({**parent, **extra}, "engine.sqlite3", 1234)
                self.assertEqual(set(env), keys | extra.keys())
                self.assertEqual(env.get("SYSTEMROOT"), extra.get("SYSTEMROOT"))
                self.assertEqual(env["PATH"], parent["PATH"])
                self.assertEqual(env["PYTHONPATH"], str(ENGINE))
                self.assertEqual(env["EMAIL_HOST"], "127.0.0.1")


class RealStartTests(unittest.TestCase):
    """``python -m engine_email`` with no Fastmail credential: it starts, idles, answers, refuses a second copy."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env = child_environment(os.environ, os.path.join(directory.name, "engine.sqlite3"), free_port())
        self.http = httpx.Client(trust_env=False, timeout=3)
        self.addCleanup(self.http.close)

    def spawn(self):
        lock = Path(self.env["EMAIL_DATABASE"] + ".lock")
        process = subprocess.Popen([sys.executable, "-B", "-m", "engine_email"], env=self.env, cwd=str(ENGINE),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self.stop, process, lock)
        return process

    def stop(self, process, lock):
        with process.stdout:
            status = process.poll()
            if status is not None:
                self.fail(f"engine exited before explicit stop (status {status})")
            try:
                # Recheck this file after stop and stream closure, before directory cleanup.
                self.addCleanup(self.check_released, lock, lock.stat())
                with self.assertRaises((BlockingIOError, PermissionError), msg="running engine did not hold its lock"):
                    instance_lock.release(instance_lock.acquire(lock))
            finally:
                self.terminate_and_wait(process)
        self.assertTrue(process.stdout.closed, "engine output stream is still open")

    def terminate_and_wait(self, process):
        try:
            process.terminate()
            status = process.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired) as error:
            process.kill()
            status = process.wait(timeout=10)
            self.fail(f"engine stop failed with {type(error).__name__}, forced kill returned {status}")
        # Popen.terminate uses exit code 1 on Windows and SIGTERM on POSIX.
        self.assertIn(status, (0, 1 if os.name == "nt" else -signal.SIGTERM), "unexpected engine exit after stop")

    def check_released(self, lock, held):
        # acquire can create a missing file. Require the existing one.
        self.assertTrue(lock.is_file(), "database lock disappeared during shutdown")
        handle = instance_lock.acquire(lock)
        try:
            self.assertTrue(os.path.samestat(held, os.fstat(handle)), "database lock was replaced")
        finally:
            instance_lock.release(handle)
        with self.assertRaises(OSError):
            os.fstat(handle)

    def url(self, path):
        return "http://127.0.0.1:%s%s" % (self.env["EMAIL_PORT"], path)

    def test_starts_without_fastmail_serves_accounts_and_holds_the_single_instance_lock(self):
        process = self.spawn()
        deadline, live = time.monotonic() + 30, None
        while time.monotonic() < deadline and live is None:
            if process.poll() is not None:
                self.fail(f"engine exited before health (status {process.returncode})")
            try:
                live = self.http.get(self.url("/health/live"))
            except httpx.HTTPError:
                time.sleep(0.2)
        self.assertIsNotNone(live, "engine did not come up")
        self.assertEqual(live.json(), {"live": True, "service": "engine-email", "provider": "fastmail"})
        admin = {"Authorization": "Bearer " + ADMIN}
        self.assertEqual(self.http.get(self.url("/accounts"), headers=admin).json(), {"accounts": []})
        self.assertEqual(self.http.get(self.url("/arrivals"), headers=admin).json(), {"items": [], "latest": 0})
        fastmail = self.http.get(self.url("/fastmail"), headers=admin)
        self.assertEqual((fastmail.status_code, fastmail.json()), (409, {"error": "fastmail_not_configured"}))
        self.assertEqual(self.http.get(self.url("/accounts")).status_code, 401)
        # A second engine on the same database file is refused by the lock helper.
        second_env = {**self.env, "EMAIL_PORT": str(free_port())}
        second = subprocess.run([sys.executable, "-B", "-m", "engine_email"], env=second_env, cwd=str(ENGINE),
            capture_output=True, text=True, timeout=30)
        self.assertNotEqual(second.returncode, 0)
        self.assertTrue(any(name in second.stderr for name in ("BlockingIOError", "PermissionError", "OSError")),
            f"expected a lock refusal from the second engine (status {second.returncode})")

    def test_the_engine_still_refuses_to_start_with_bad_tokens(self):
        self.env["EMAIL_READ_TOKEN"] = "short"
        done = subprocess.run([sys.executable, "-B", "-m", "engine_email"], env=self.env, cwd=str(ENGINE),
            capture_output=True, text=True, timeout=30)
        self.assertNotEqual(done.returncode, 0)
        self.assertTrue("distinct read and send tokens" in done.stderr,
            f"expected a settings refusal from the engine (status {done.returncode})")


if __name__ == "__main__":
    unittest.main()
