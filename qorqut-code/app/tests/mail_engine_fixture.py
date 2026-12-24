"""One private mail instance with a small stand-in engine, for the tests of ``mail_engine.supervisor``.

``Scene`` makes a temporary installation and a package named ``engine_email`` that is first on the children's ``PYTHONPATH``. The
stand-in runs through the real ``qorqut.mail_engine.entry``, so it writes the real ownership record and obeys the real stop
request, and it takes its database lock with an unchanged copy of the real ``instance_lock.py``. It can be started directly,
behind a launcher (so the pid its starter sees is not its own), by a ``MailEngine`` in this process, or by a ``MailEngine`` in a
separate service process that a test kills.

Every process is ended through the private ``quit`` file, which the stand-in watches, or through the ``Popen`` object that
started it. No pid read from a file is ever signalled. A stand-in also ends by itself after ``LIFETIME`` seconds.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import engine_email.instance_lock as real_lock
import httpx
from qorqut_system import locks
from qorqut_system.supervised_process import probe_lock

from qorqut.mail_engine import files, owner
from qorqut.mail_engine.client import ENDPOINT_FILE, engine_directory
from qorqut.mail_engine.supervisor import child_environment, free_port

LIFETIME = 90
LOCK_FILE = "engine.sqlite3.lock"
PRIVATE_FILES = (owner.OWNER_FILE, owner.LAUNCH_FILE, owner.STOP_FILE, ENDPOINT_FILE)
ENTRY = [sys.executable, "-B", "-m", "qorqut.mail_engine.entry"]

# The stand-in: /health/live, and /accounts with the bearer administration token. Files in ROOT change what it does: ``quit``
# ends it, ``unhealthy`` makes it answer 503, ``stubborn`` makes it ignore the signal that asks it to stop,
# ``slow`` holds it up before it takes its lock and writes its record, and ``helper`` makes it start a program that outlives it
# until ``helper-quit`` is there.
STUB = r"""
import json, os, signal, socketserver, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from qorqut_system import locks
from . import instance_lock
ROOT, LIFETIME = %r, %r
def there(name): return os.path.exists(os.path.join(ROOT, name))
env = dict(os.environ)
held = {}
HELPER = '''
import os, sys, time
from qorqut_system import locks
handle = locks.open_lock(sys.argv[1], "helper-alive", create=True); handle.acquire()
while os.path.isdir(sys.argv[1]) and not os.path.exists(os.path.join(sys.argv[1], "helper-quit")): time.sleep(0.05)
'''
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status); self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def allowed(self):
        return self.headers.get("authorization") == "Bearer " + env["EMAIL_ADMIN_TOKEN"]
    def do_GET(self):
        if self.path == "/health/live": return self.send(503 if there("unhealthy") else 200, {"status": "live"})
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
def watch(server):
    end = time.monotonic() + LIFETIME
    while time.monotonic() < end and not there("quit"): time.sleep(0.05)
    server.shutdown()
def main():
    alive = locks.open_lock(ROOT, "alive", create=True); alive.acquire(exclusive=False)
    with open(os.path.join(ROOT, "starts"), "a") as starts: starts.write("%%d\n" %% os.getpid())
    with open(os.path.join(ROOT, "child-env.json"), "w") as out: out.write(json.dumps(env))
    if there("helper"): subprocess.Popen([sys.executable, "-c", HELPER, ROOT])
    if there("stubborn"): signal.signal(signal.SIGTERM, signal.SIG_IGN)
    end = time.monotonic() + LIFETIME
    while there("slow") and not there("quit") and time.monotonic() < end: time.sleep(0.05)
    handle = instance_lock.acquire(env["EMAIL_DATABASE"] + ".lock")
    try:
        server = Server((env["EMAIL_HOST"], int(env["EMAIL_PORT"])), Handler)
        threading.Thread(target=watch, args=(server,), daemon=True).start()
        server.serve_forever(0.05)
    finally:
        instance_lock.release(handle)
if __name__ == "__main__": main()
"""
LAUNCHER = "import subprocess, sys\nraise SystemExit(subprocess.call([sys.executable, *sys.argv[1:]]%s))\n"
# The service a test kills: one ``MailEngine`` with the accounts it is given.
SERVICE = r"""
import json, sys, time
from pathlib import Path
from types import SimpleNamespace
from qorqut.mail_engine.supervisor import MailEngine
paths = SimpleNamespace(instance_root=Path(sys.argv[1]))
engine = MailEngine(paths, SimpleNamespace(mail_accounts=lambda: json.loads(sys.argv[4])),
                    command=json.loads(sys.argv[2]), backoff=(0.05, 0.2), health_timeout=10)
engine.start()
time.sleep(float(sys.argv[3]))
"""
SLEEPER = "import time; time.sleep(%d)" % LIFETIME
# What a Python child needs from the system on Windows (without SYSTEMROOT it cannot open a socket).
SYSTEM = {name: os.environ[name] for name in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP") if name in os.environ}


def until(condition, seconds=15.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.05)
    return None


class Scene:
    """The installation ``<temporary>/instance``. ``case`` is the test case; everything is ended and removed at its cleanup."""

    def __init__(self, case):
        self.case = case
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.children = []
        case.addCleanup(self.close)
        self.paths = SimpleNamespace(instance_root=self.root / "instance")
        self.directory = engine_directory(self.paths)
        self.instance = owner.instance_text(self.paths)
        stub = self.root / "stub" / "engine_email"
        stub.mkdir(parents=True)
        (stub / "__init__.py").write_text("")
        (stub / "__main__.py").write_text(STUB % (str(self.root), LIFETIME))
        shutil.copyfile(real_lock.__file__, stub / "instance_lock.py")
        self.launcher = self.root / "launcher.py"
        self.launcher.write_text(LAUNCHER % "")
        inherited = [item for item in os.environ.get("PYTHONPATH", "").split(os.pathsep) if item]
        self.environment = {**SYSTEM, "PATH": os.environ.get("PATH", ""), "HOME": str(self.root), "TMPDIR": str(self.root),
                            "PYTHONPATH": os.pathsep.join([str(stub.parent), *inherited])}

    # -- starting --------------------------------------------------------------------------------------------------
    def command(self, *, launcher=False) -> list:
        """The engine's command without its launch token, as ``MailEngine`` takes it."""
        return [sys.executable, "-B", str(self.launcher), *ENTRY[1:]] if launcher else list(ENTRY)

    def popen(self, command, **options):
        """``subprocess.Popen`` whose child is ended with the scene."""
        child = subprocess.Popen(command, **options)
        self.children.append(child)
        return child

    def engine(self, launch="earlier", *, launcher=False, publish=True) -> SimpleNamespace:
        """Start an engine as an earlier supervisor did, and wait until it is healthy and has written its record."""
        files.private_directory(self.directory)
        port, admin = free_port(), "a" * 40
        note = owner.launch_note(instance=self.instance, launch=launch)
        owner.write_launch(self.directory, note)
        process = self.popen([*self.command(launcher=launcher), launch], cwd=str(self.directory), stdin=subprocess.DEVNULL,
                             env=child_environment(self.environment, host="127.0.0.1", port=port, admin=admin, read="r" * 40,
                                                   send="s" * 40, database=self.directory / "engine.sqlite3"))
        url = f"http://127.0.0.1:{port}"
        self.case.assertTrue(until(lambda: self.answers(url)), "the earlier engine did not become healthy")
        kind, record = owner.read_owner(self.directory, self.instance)
        self.case.assertEqual((kind, record and record["launch"]), (owner.VALID, launch))
        if publish:
            endpoint = {"url": url, "token": admin, "pid": process.pid, "started_at": owner.now()}
            owner.write_launch(self.directory, owner.published_note(note, url=url, pid=process.pid, started_at=endpoint["started_at"]))
            files.write_private(self.directory, ENDPOINT_FILE, json.dumps(endpoint).encode())
        return SimpleNamespace(process=process, record=record, url=url)

    def service(self, *, launcher=False, accounts=()) -> subprocess.Popen:
        """Start a separate service process with its own ``MailEngine``, and wait for a new endpoint file. What it prints goes
        to ``service.log``."""
        before = self.endpoint()
        with open(self.root / "service.log", "ab") as log:
            child = self.popen([sys.executable, "-B", "-c", SERVICE, str(self.paths.instance_root), json.dumps(self.command(launcher=launcher)),
                                str(LIFETIME), json.dumps(list(accounts))], env=self.environment, cwd=str(self.root),
                               stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.case.assertTrue(until(lambda: self.endpoint() not in (None, before), 25), "the service did not publish its engine")
        return child

    def unrelated(self) -> subprocess.Popen:
        """A child whose command is ``python -m engine_email`` too, and which has nothing to do with this installation."""
        package = self.root / "other" / "engine_email"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text(SLEEPER)
        return self.popen([sys.executable, "-B", "-m", "engine_email"], cwd=str(self.root), stdin=subprocess.DEVNULL,
                          env={**self.environment, "PYTHONPATH": str(package.parent)})

    def set(self, name, on=True):
        """Switch ``quit``, ``unhealthy``, ``slow``, ``helper`` or ``stubborn`` (the last two are read when an engine
        starts) on or off."""
        (self.root / name).touch() if on else (self.root / name).unlink()

    # -- looking ---------------------------------------------------------------------------------------------------
    def endpoint(self):
        try:
            return json.loads((self.directory / ENDPOINT_FILE).read_text())
        except (OSError, ValueError):
            return None

    def record(self):
        return owner.read_owner(self.directory, self.instance)[1]

    @staticmethod
    def answers(url) -> bool:
        try:
            with httpx.Client(timeout=2, trust_env=False) as client:
                return client.get(url + "/health/live").status_code == 200
        except httpx.HTTPError:
            return False

    def starts(self) -> int:
        """How many times an engine began to run."""
        path = self.root / "starts"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def lock_free(self) -> bool:
        return probe_lock(self.directory, LOCK_FILE).free

    def engines_alive(self) -> bool:
        """Whether any stand-in still runs, whatever became of its lock file: each holds ``alive`` shared for its whole life."""
        handle = locks.open_lock(self.root, "alive", create=True)
        try:
            handle.acquire(exclusive=True, wait=False)
        except BlockingIOError:
            return True
        finally:
            handle.close()
        return False

    def helper_runs(self) -> bool:
        """Whether the program started by an engine (``helper``) runs."""
        return not probe_lock(self.root, "helper-alive").free

    def snapshot(self) -> dict:
        """The private files as they are now, by name. Give it to ``changed``, never to an assertion that would print it."""
        return {name: (self.directory / name).read_bytes() for name in PRIVATE_FILES if (self.directory / name).exists()}

    def changed(self, before) -> list:
        """The names of the private files that are not what they were: changed, new or gone."""
        now = self.snapshot()
        return sorted(name for name in {*before, *now} if before.get(name) != now.get(name))

    # -- one situation each ----------------------------------------------------------------------------------------
    def replace_lock(self):
        """Rename a new file over the lock file. The first file keeps another name, so its inode cannot be used again."""
        lock, new = self.directory / LOCK_FILE, self.directory / "new.lock"
        os.link(lock, self.root / "first.lock")
        new.touch(mode=0o600)
        os.replace(new, lock)

    def remove_lock(self):
        (self.directory / LOCK_FILE).unlink()

    def make_lock(self):
        """The lock file of an earlier run that ended: there, and free."""
        real_lock.release(real_lock.acquire(files.private_directory(self.directory) / LOCK_FILE))

    def damage_record(self):
        files.write_private(self.directory, owner.OWNER_FILE, b"{not json")

    def change_record(self, **fields):
        """Write the record again with other values, for example ``instance`` (a copied folder), ``birth`` or ``launch``."""
        files.write_private(self.directory, owner.OWNER_FILE, json.dumps({**self.record(), **fields}).encode())

    # -- the end ---------------------------------------------------------------------------------------------------
    def close(self, seconds=15.0):
        """End everything this scene started and remove its folder. An engine that is still there afterwards is an error."""
        try:
            for child in self.children:
                if child.poll() is None and child.args[2:4] == ["-c", SERVICE]:
                    child.kill()                # first, or it would start its engine again
                    child.wait()
            self.set("quit")
            self.set("helper-quit")
            ended = until(lambda: not self.engines_alive(), seconds)
            for child in self.children:
                if child.poll() is None:
                    try:
                        child.wait(timeout=1)   # a launcher ends right after its engine
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
        finally:
            self.temporary.cleanup()
        if not ended:
            raise AssertionError("A stand-in engine did not end")
