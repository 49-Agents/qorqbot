"""Project secrets reach a terminal session without appearing on any command line."""
from pathlib import Path
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

BROKER = Path(__file__).resolve().parents[2] / "dashboard" / "pty_broker.py"
SPEC = importlib.util.spec_from_file_location("pty_broker_under_test", BROKER)
broker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(broker)

SECRET = "placeholder-TOPSECRET 'quoted' $HOME `x`\nline2"


class WrapperTests(unittest.TestCase):
    def test_command_line_holds_no_value_and_file_is_private(self):
        cmd, path = broker._with_private_env({"A_KEY": SECRET}, ["echo", "hi"])
        try:
            self.assertNotIn("TOPSECRET", " ".join(cmd))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        finally:
            os.unlink(path)

    def test_value_arrives_exactly_and_file_is_deleted(self):
        cmd, path = broker._with_private_env({"A_KEY": SECRET}, ["/bin/sh", "-c", 'printf %s "$A_KEY"'])
        out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
        self.assertEqual(out, SECRET)
        self.assertFalse(os.path.exists(path))

    def test_invalid_name_is_refused_and_leaves_no_file(self):
        def ours():
            return {n for n in os.listdir(tempfile.gettempdir()) if n.startswith("qorqut-env-")}

        before = ours()
        with self.assertRaises(ValueError):
            broker._with_private_env({"BAD NAME": "x"}, ["true"])
        self.assertEqual(ours() - before, set())

    def test_failed_session_start_removes_file(self):
        seen = {}

        def fake_tmux(*args, **kw):
            seen["args"] = args
            return 1, "boom"

        with mock.patch.object(broker, "tmux", fake_tmux), mock.patch.object(broker, "session_alive", lambda n: False):
            before = set(os.listdir(tempfile.gettempdir()))
            with self.assertRaises(RuntimeError):
                broker.ensure_session("s", ["true"], "/tmp", env={"A_KEY": SECRET})
            self.assertNotIn("TOPSECRET", " ".join(seen["args"]))
            self.assertNotIn("-e", seen["args"])
            leftover = [n for n in set(os.listdir(tempfile.gettempdir())) - before if n.startswith("qorqut-env-")]
            self.assertEqual(leftover, [])


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class RealTmuxTests(unittest.TestCase):
    def test_server_command_line_never_shows_secret(self):
        sock = f"secrets-argv-test-{os.getpid()}"
        out = Path(tempfile.mkdtemp()) / "seen"
        with mock.patch.object(broker, "TMUX_SOCK", sock):
            try:
                broker.ensure_session("t1", ["/bin/sh", "-c", f'printf %s "$A_KEY" > {out}; sleep 5'],
                                      "/tmp", env={"A_KEY": "placeholder-ARGVCHECK"})
                for _ in range(50):
                    if out.exists() and out.read_text():
                        break
                    time.sleep(0.1)
                self.assertEqual(out.read_text(), "placeholder-ARGVCHECK")
                ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
                self.assertNotIn("ARGVCHECK", ps)
            finally:
                broker.tmux("kill-server")
                shutil.rmtree(out.parent, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
