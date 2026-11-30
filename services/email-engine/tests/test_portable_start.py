"""The engine must start on Windows too (no module-level ``fcntl``), take its single-instance lock through one helper, and
keep ``python -m engine_email`` working, now also without a Fastmail credential. The Windows branch is exercised with a
stand-in ``msvcrt``; the real start is a child process on a loopback port that never talks to any provider."""
import ast
import os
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


class RealStartTests(unittest.TestCase):
    """``python -m engine_email`` with no Fastmail credential: it starts, idles, answers, refuses a second copy."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ENGINE), "EMAIL_HOST": "127.0.0.1",
            "EMAIL_DATABASE": os.path.join(directory.name, "engine.sqlite3"), "EMAIL_READ_TOKEN": "r" * 40,
            "EMAIL_SEND_TOKEN": "s" * 40, "EMAIL_ADMIN_TOKEN": ADMIN, "EMAIL_PORT": str(free_port())}
        self.http = httpx.Client(trust_env=False, timeout=3)
        self.addCleanup(self.http.close)

    def spawn(self):
        process = subprocess.Popen([sys.executable, "-B", "-m", "engine_email"], env=self.env, cwd=str(ENGINE),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        def stop():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if process.stdout:
                process.stdout.close()
        self.addCleanup(stop)
        return process

    def url(self, path):
        return "http://127.0.0.1:%s%s" % (self.env["EMAIL_PORT"], path)

    def test_starts_without_fastmail_serves_accounts_and_holds_the_single_instance_lock(self):
        process = self.spawn()
        deadline, live = time.monotonic() + 30, None
        while time.monotonic() < deadline and live is None:
            if process.poll() is not None:
                self.fail("engine exited early: " + (process.stdout.read() or "")[-1500:])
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
            second.stderr[-1500:])

    def test_the_engine_still_refuses_to_start_with_bad_tokens(self):
        self.env["EMAIL_READ_TOKEN"] = "short"
        done = subprocess.run([sys.executable, "-B", "-m", "engine_email"], env=self.env, cwd=str(ENGINE),
            capture_output=True, text=True, timeout=30)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("distinct read and send tokens", done.stderr)


if __name__ == "__main__":
    unittest.main()
