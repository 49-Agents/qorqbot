"""``mail_engine.supervisor.MailEngine``: a real child process (a tiny loopback server) started, handed accounts, restarted, stopped."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from qorqut_operations.contracts import DomainError

from qorqut.mail_engine import supervisor
from qorqut.mail_engine.client import ENDPOINT_FILE, Engine, account_id_for, engine_directory
from qorqut.mail_engine.supervisor import MailEngine, child_environment, free_port

# The stand-in engine: serves /health/live, and /accounts with the bearer administration token, and writes its environment to
# the file named by its one argument.
FAKE = r"""
import json, os, socketserver, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
env = dict(os.environ)
open(sys.argv[1], "w").write(json.dumps(env))
held = {}
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status); self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def allowed(self):
        return self.headers.get("authorization") == "Bearer " + env["EMAIL_ADMIN_TOKEN"]
    def do_GET(self):
        if self.path == "/health/live": return self.send(200, {"status": "live"})
        if not self.allowed(): return self.send(401, {"error": "unauthorized"})
        if self.path == "/accounts": return self.send(200, {"accounts": [{"account_id": k, "kind": "gmail", "address": v["address"], "state": "ready"} for k, v in held.items()]})
        self.send(404, {"error": "not_found"})
    def do_PUT(self):
        if not self.allowed(): return self.send(401, {"error": "unauthorized"})
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", "0"))))
        held[self.path.rsplit("/", 1)[1]] = body
        self.send(200, {"account_id": self.path.rsplit("/", 1)[1], "state": "ready"})
class Server(HTTPServer):
    def server_bind(self):
        # HTTPServer looks up the host's full name before it listens, which can take longer than the health wait on a Mac.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]
Server((env["EMAIL_HOST"], int(env["EMAIL_PORT"])), Handler).serve_forever()
"""
# What a Python child needs from the system on Windows (without SYSTEMROOT it cannot open a socket); all are on the allow-list.
SYSTEM = {name: os.environ[name] for name in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP") if name in os.environ}
SLEEPER = "import time; time.sleep(120)"


def reap(process):
    if process.poll() is None:
        process.kill()
    process.wait()


def until(condition, seconds=15.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.05)
    return None


class SupervisorCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.paths = SimpleNamespace(instance_root=self.root / "instance")
        self.env_out = self.root / "child-env.json"
        self.accounts = []
        self.selection = SimpleNamespace(mail_accounts=lambda: list(self.accounts))
        self.engines = []

    def engine(self, command=None, **options):
        options.setdefault("environ", {**SYSTEM, "PATH": os.environ.get("PATH", ""), "HOME": str(self.root),
                                       "SECRET_TOKEN": "leak-me", "FASTMAIL_API_TOKEN": "leak-fastmail",
                                       "EMAIL_READ_TOKEN": "leak-read", "LC_ALL": "C"})
        options.setdefault("backoff", (0.05, 0.2))
        options.setdefault("health_timeout", 10)
        engine = MailEngine(self.paths, self.selection, command=command or [sys.executable, "-c", FAKE, str(self.env_out)], **options)
        self.engines.append(engine)
        self.addCleanup(self.finish, engine)
        return engine

    @staticmethod
    def finish(engine):
        try:
            engine.stop(timeout=5)
        except Exception:  # noqa: BLE001
            pass

    def endpoint_path(self):
        return engine_directory(self.paths) / ENDPOINT_FILE

    def endpoint(self):
        try:
            return json.loads(self.endpoint_path().read_text())
        except (OSError, ValueError):
            return None

    def started(self, engine):
        engine.start()
        data = until(self.endpoint)
        if data is None:
            log = self.paths.instance_root / "logs" / "mail-engine" / "engine.log"
            tail = log.read_bytes()[-2000:].decode("utf-8", "replace") if log.exists() else "(no engine log)"
            self.fail(f"the endpoint file did not appear (supervisor {engine.state}); the child's log ends:\n{tail}")
        return data


class Running(SupervisorCase):
    def test_the_child_is_started_and_the_endpoint_file_is_private_and_removed_at_stop(self):
        engine = self.engine()
        data = self.started(engine)
        self.assertEqual(set(data), {"url", "token", "pid", "started_at"})
        self.assertRegex(data["url"], r"^http://127\.0\.0\.1:\d+$")
        self.assertGreaterEqual(len(data["token"]), 32)
        self.assertEqual(data["pid"], engine.process.pid)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.endpoint_path().stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.endpoint_path().parent.stat().st_mode), 0o700)
        self.assertTrue(engine.running())
        self.assertEqual(Engine(self.paths).accounts(), [])           # the client works with the file
        process = engine.process
        engine.stop()
        self.assertFalse(engine.running())
        self.assertIsNotNone(process.poll())
        self.assertFalse(self.endpoint_path().exists())
        with self.assertRaises(DomainError) as caught:
            Engine(self.paths).accounts()
        self.assertEqual((caught.exception.code, caught.exception.retryable), ("operation_unavailable", True))

    def test_the_child_gets_only_the_allow_listed_environment_and_its_own_loopback_settings(self):
        engine = self.engine()
        data = self.started(engine)
        env = json.loads(until(lambda: self.env_out.read_text() if self.env_out.exists() and self.env_out.stat().st_size else None))
        for leaked in ("SECRET_TOKEN", "FASTMAIL_API_TOKEN"):
            self.assertNotIn(leaked, env)
        self.assertEqual((env["EMAIL_HOST"], env["LC_ALL"]), ("127.0.0.1", "C"))
        self.assertEqual(data["url"], f"http://127.0.0.1:{env['EMAIL_PORT']}")
        self.assertEqual(env["EMAIL_ADMIN_TOKEN"], data["token"])
        tokens = [env["EMAIL_ADMIN_TOKEN"], env["EMAIL_READ_TOKEN"], env["EMAIL_SEND_TOKEN"]]
        self.assertEqual(len(set(tokens)), 3)                         # the leaked read token was replaced by a random one
        self.assertNotIn("leak-read", tokens)
        self.assertTrue(all(len(token) >= 32 and token.isascii() for token in tokens))
        self.assertEqual(Path(env["EMAIL_DATABASE"]), engine_directory(self.paths) / "engine.sqlite3")
        self.assertFalse([name for name in env if name.startswith("FASTMAIL")])

    def test_every_start_has_a_new_port_token_and_pid(self):
        engine = self.engine()
        first = self.started(engine)
        engine.stop()
        second = self.started(engine)
        self.assertNotEqual(first["token"], second["token"])
        self.assertNotEqual(first["pid"], second["pid"])

    def test_the_child_log_is_in_the_instance_logs_and_private(self):
        engine = self.engine()
        self.started(engine)
        log = self.paths.instance_root / "logs" / "mail-engine" / "engine.log"
        self.assertTrue(log.exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

    def test_stop_before_start_and_twice_is_fine(self):
        engine = self.engine()
        engine.stop()
        self.started(engine)
        engine.stop()
        engine.stop()
        self.assertFalse(engine.running())


class Accounts(SupervisorCase):
    ACCOUNT = {"address": "me@example.com", "client_id": "cid", "client_secret": "csecret", "refresh_token": "rkey"}

    def test_every_account_the_selection_lists_is_handed_over_at_start(self):
        self.accounts = [self.ACCOUNT, {**self.ACCOUNT, "address": "you@example.com"}]
        engine = self.engine()
        self.started(engine)
        held = until(lambda: len(Engine(self.paths).accounts()) == 2 and Engine(self.paths).accounts())
        self.assertEqual(sorted(item["address"] for item in held), ["me@example.com", "you@example.com"])
        self.assertEqual({item["account_id"] for item in held}, {account_id_for("me@example.com"), account_id_for("you@example.com")})

    def test_no_account_is_fine_and_the_engine_still_runs(self):
        engine = self.engine()
        self.started(engine)
        self.assertEqual(Engine(self.paths).accounts(), [])
        self.assertTrue(engine.running())

    def test_a_refused_account_does_not_stop_the_others_and_no_log_line_names_it(self):
        self.accounts = [{"address": "bad@example.com"}, self.ACCOUNT]           # the first is not a complete account
        engine = self.engine()
        with self.assertLogs(supervisor.LOGGER, level="WARNING") as logged:
            self.started(engine)
            held = until(lambda: Engine(self.paths).accounts())
        self.assertEqual([item["address"] for item in held], ["me@example.com"])
        text = " ".join(logged.output)
        for word in ("bad@example.com", "me@example.com", "csecret", "rkey"):
            self.assertNotIn(word, text)
        self.assertIn("validation_error", text)

    def test_a_selection_that_fails_hands_over_nothing_and_the_engine_keeps_running(self):
        def broken():
            raise RuntimeError("a bad extension")
        self.selection = SimpleNamespace(mail_accounts=broken)
        engine = self.engine()
        self.started(engine)
        self.assertEqual(Engine(self.paths).accounts(), [])
        self.assertTrue(engine.running())

    def test_an_account_the_engine_lost_is_handed_over_again(self):
        self.accounts = [self.ACCOUNT]
        engine = self.engine(reconcile_seconds=0.2)
        self.started(engine)
        until(lambda: Engine(self.paths).accounts())
        self.accounts.append({**self.ACCOUNT, "address": "later@example.com"})      # added after the first hand-over
        held = until(lambda: len(Engine(self.paths).accounts()) == 2 and Engine(self.paths).accounts())
        self.assertIsNotNone(held)


class Restart(SupervisorCase):
    def test_a_dead_child_is_started_again_with_a_new_token_and_its_accounts_handed_over_again(self):
        self.accounts = [Accounts.ACCOUNT]
        engine = self.engine()
        first = self.started(engine)
        until(lambda: Engine(self.paths).accounts())
        engine.process.kill()
        second = until(lambda: (data := self.endpoint()) and data["pid"] != first["pid"] and data)
        self.assertIsNotNone(second, "no new endpoint after the child died")
        self.assertNotEqual(second["token"], first["token"])
        held = until(lambda: Engine(self.paths).accounts())
        self.assertEqual([item["address"] for item in held], ["me@example.com"])
        self.assertTrue(engine.running())

    def test_the_endpoint_file_of_a_dead_child_is_gone_until_the_next_one_is_healthy(self):
        engine = self.engine(backoff=(0.5, 0.5))
        first = self.started(engine)
        engine.process.kill()
        self.assertTrue(until(lambda: not self.endpoint_path().exists() or self.endpoint()["pid"] != first["pid"], 5))

    def test_a_child_that_dies_at_once_is_retried_with_a_growing_wait_and_never_for_ever_after_stop(self):
        starts = []

        def popen(command, **options):
            starts.append(time.monotonic())
            return subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"], **{k: v for k, v in options.items() if k != "env"})
        engine = self.engine(popen=popen, backoff=(0.05, 0.4))
        engine.start()
        self.assertTrue(until(lambda: len(starts) >= 5, 20))         # a Windows child takes longer to start and end
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertGreater(gaps[3], gaps[0])                         # doubling
        self.assertLess(max(gaps), 3.0)                              # capped
        self.assertFalse(self.endpoint_path().exists())
        engine.stop()
        count = len(starts)
        time.sleep(0.6)
        self.assertEqual(len(starts), count)

    def test_a_child_that_never_answers_is_ended_and_started_again(self):
        starts = []

        def popen(command, **options):
            process = subprocess.Popen([sys.executable, "-c", SLEEPER], **{k: v for k, v in options.items() if k != "env"})
            starts.append(process)
            self.addCleanup(reap, process)
            return process
        engine = self.engine(popen=popen, health_timeout=0.5)
        engine.start()
        self.assertTrue(until(lambda: len(starts) >= 2, 10))
        self.assertIsNotNone(starts[0].poll())
        self.assertFalse(self.endpoint_path().exists())

    def test_a_failing_spawn_is_a_retry_not_the_end_of_the_service(self):
        calls = []

        def popen(command, **options):
            calls.append(1)
            raise OSError("no such file")
        engine = self.engine(popen=popen)
        with self.assertLogs(supervisor.LOGGER, level="WARNING"):
            engine.start()
            self.assertTrue(until(lambda: len(calls) >= 3, 10))
        self.assertTrue(engine.running())


class Dormant(SupervisorCase):
    def test_a_runtime_without_the_engine_package_stays_quiet_and_unavailable(self):
        engine = MailEngine(self.paths, self.selection, environ={})
        self.addCleanup(self.finish, engine)
        with mock.patch.object(supervisor.importlib.util, "find_spec", return_value=None), \
                self.assertLogs(supervisor.LOGGER, level="WARNING"):
            engine.start()
        self.assertFalse(engine.running())
        self.assertEqual(engine.state, "unavailable")
        self.assertIsNone(engine.thread)
        with self.assertRaises(DomainError) as caught:
            Engine(self.paths).accounts()
        self.assertEqual(caught.exception.code, "operation_unavailable")
        engine.stop()


@unittest.skipUnless(os.name == "posix", "reads /proc or ps")
class Orphans(SupervisorCase):
    def stale(self, pid):
        directory = engine_directory(self.paths)
        directory.mkdir(parents=True, mode=0o700)
        path = directory / ENDPOINT_FILE
        path.write_text(json.dumps({"url": "http://127.0.0.1:9", "token": "x" * 40, "pid": pid, "started_at": "then"}))
        path.chmod(0o600)

    def test_an_engine_left_by_a_killed_service_is_ended_and_its_file_replaced(self):
        module = self.root / "stub"
        module.mkdir()
        (module / "engine_email.py").write_text("import time\ntime.sleep(120)\n")
        orphan = subprocess.Popen([sys.executable, "-m", "engine_email"], env={**os.environ, "PYTHONPATH": str(module)})
        self.addCleanup(reap, orphan)
        self.assertTrue(until(lambda: supervisor._looks_like_engine(orphan.pid), 5))
        self.stale(orphan.pid)
        engine = self.engine()
        engine.start()
        data = until(lambda: (found := self.endpoint()) and found["pid"] != orphan.pid and found)     # not the stale file
        self.assertIsNotNone(data, "the stale endpoint file was not replaced")
        self.assertIsNotNone(orphan.poll())
        self.assertEqual(data["pid"], engine.process.pid)

    def test_a_process_that_is_not_the_engine_is_never_ended(self):
        other = subprocess.Popen([sys.executable, "-c", SLEEPER])
        self.addCleanup(reap, other)
        self.stale(other.pid)
        self.assertFalse(supervisor._looks_like_engine(other.pid))
        engine = self.engine()
        self.started(engine)
        self.assertIsNone(other.poll())

    def test_the_command_line_check_is_exact(self):
        for line, expected in (("python -m engine_email", True), ("/x/python -B -m engine_email --x", True),
                               ("python -m engine_email_other", False), ("grep engine_email", False), ("python engine_email.py", False)):
            with mock.patch.object(supervisor.Path, "read_bytes", return_value=line.replace(" ", "\0").encode()):
                self.assertEqual(supervisor._looks_like_engine(1234), expected, line)


class Helpers(unittest.TestCase):
    def test_child_environment_is_the_allow_list_plus_the_engines_own_settings(self):
        base = {"PATH": "/bin", "LC_TIME": "C", "LANG": "C", "SECRET": "x", "EMAIL_PORT": "1", "FASTMAIL_API_TOKEN": "t", "AWS_KEY": "k"}
        env = child_environment(base, host="127.0.0.1", port=1234, admin="a" * 40, read="r" * 40, send="s" * 40, database=Path("/d/e.sqlite3"))
        self.assertEqual(set(env), {"PATH", "LC_TIME", "LANG", "EMAIL_HOST", "EMAIL_PORT", "EMAIL_ADMIN_TOKEN", "EMAIL_READ_TOKEN",
                                    "EMAIL_SEND_TOKEN", "EMAIL_DATABASE", "PYTHONUNBUFFERED"})
        self.assertEqual((env["EMAIL_PORT"], env["EMAIL_DATABASE"]), ("1234", str(Path("/d/e.sqlite3"))))

    def test_free_port_is_a_loopback_port_nobody_listens_on(self):
        port = free_port()
        self.assertTrue(1024 <= port <= 65535)
        import socket
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))                           # still free


if __name__ == "__main__":
    unittest.main()
