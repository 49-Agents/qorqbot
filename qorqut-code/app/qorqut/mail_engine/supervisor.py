"""Service ``mail_engine``: the email engine as a child process of this installation.

``MailEngine.start()`` returns at once and a thread does the work: run ``python -m engine_email`` on a free loopback port
with a fresh administration token, wait until ``/health/live`` answers, write ``<instance>/private/extensions/mail/endpoint.json``
(0600, atomic), hand the engine every account the selected extensions list (``ExtensionSet.mail_accounts``) and then watch
the child. A child that dies is started again after 1 s, then 2 s, 4 s ... up to 60 s between attempts (a child that ran for
a minute resets that), and its accounts are handed over again, because the engine keeps credentials in memory only.
``stop()`` ends the child and removes the endpoint file.

The child gets only what it needs, never this service's environment: a small list of system variables (path, home, locale,
temporary folder, proxy and certificate settings, ``PYTHONPATH``), its own host, port, tokens and database path. The engine's
read and send tokens are random values nobody else is given (the engine requires them; this installation's engine has no
project mailboxes). No Fastmail value is ever set here: an installation that uses Fastmail through an engine of its own keeps
using that engine, and this one takes nothing over.

Linux, Mac and Windows: no ``fcntl``, no ``preexec_fn``. The child stays in this service's process group on Linux and Mac (so
an init system that ends the service ends the child too) and gets its own process group and no console window on Windows,
where it is ended with ``terminate``. A child left behind by a service that was killed is found through the old endpoint file
and ended when its command line shows it is the engine.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time

import httpx

from . import files
from .client import ENDPOINT_FILE, Engine, account_id_for, engine_directory

LOGGER = logging.getLogger(__name__)

DATABASE_FILE = "engine.sqlite3"
LOG_LIMIT = 2 * 1024 * 1024
BACKOFF_FIRST, BACKOFF_LAST = 1.0, 60.0
HEALTHY_RUN_SECONDS = 60.0
HEALTH_TIMEOUT = 30.0
RECONCILE_SECONDS = 60.0
# What the child may inherit. Anything else in this service's environment (tokens, keys, ``EMAIL_*``, ``FASTMAIL_*``) stays here.
INHERITED = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR",
    "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
    "no_proxy", "all_proxy"})


def child_environment(base, *, host, port, admin, read, send, database) -> dict:
    """The child's whole environment."""
    environment = {name: value for name, value in base.items() if name in INHERITED or name.startswith("LC_")}
    environment.update(EMAIL_HOST=host, EMAIL_PORT=str(port), EMAIL_ADMIN_TOKEN=admin, EMAIL_READ_TOKEN=read,
                       EMAIL_SEND_TOKEN=send, EMAIL_DATABASE=str(database), PYTHONUNBUFFERED="1")
    return environment


def free_port(host="127.0.0.1") -> int:
    """A loopback port nothing listens on now (the engine binds it a moment later; a lost race is one more restart)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


def _looks_like_engine(pid) -> bool:
    """Whether process ``pid`` runs ``python -m engine_email``, by its command line (Linux ``/proc``, else ``ps``)."""
    try:
        line = Path(f"/proc/{int(pid)}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
    except (OSError, ValueError):
        try:
            line = subprocess.run(["ps", "-o", "command=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5).stdout
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
    return re.search(r"(?:^|\s)-m engine_email(?:\s|$)", line) is not None


class MailEngine:
    """``MailEngine(paths, selection, *, command=None, popen=subprocess.Popen, environ=None, transport=None)``.

    ``paths`` is the instance's ``InstancePaths``; ``selection`` the ``ExtensionSet`` whose ``mail_accounts()`` are handed
    over. ``command`` replaces ``[sys.executable, "-m", "engine_email"]`` (tests); ``environ`` the environment the child's
    inherited part is taken from (default ``os.environ``); ``transport`` an ``httpx`` transport for the client calls (tests)."""

    def __init__(self, paths, selection, *, command=None, popen=subprocess.Popen, environ=None, transport=None,
                 health_timeout=HEALTH_TIMEOUT, reconcile_seconds=RECONCILE_SECONDS, backoff=(BACKOFF_FIRST, BACKOFF_LAST)):
        self.paths, self.selection, self.popen, self.transport = paths, selection, popen, transport
        self.command = list(command) if command else [sys.executable, "-m", "engine_email"]
        self.environ = environ
        self.health_timeout, self.reconcile_seconds, self.backoff = health_timeout, reconcile_seconds, backoff
        self.process = self.log = self.thread = None
        self.state = "stopped"          # stopped | starting | running | unavailable
        self.stopping = threading.Event()
        self.guard = threading.RLock()

    # -- the service -----------------------------------------------------------------------------------------------
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        with self.guard:
            if self.running():
                return
            self.stopping.clear()
            if importlib.util.find_spec("engine_email") is None and self.command[1:3] == ["-m", "engine_email"]:
                # A runtime built without the engine: stay quiet, restart nothing, answer every client call as unavailable.
                self.state = "unavailable"
                LOGGER.warning("The mail engine is not installed in this runtime; it is not started")
                return
            self.state = "starting"
            self.thread = threading.Thread(target=self._run, name="mail-engine", daemon=True)
            self.thread.start()

    def stop(self, timeout=10):
        """End the child, remove the endpoint file and wait for the thread. Raises ``TimeoutError`` when the thread or the
        process is still alive afterwards (the lifetime then does not count the service as stopped)."""
        self.stopping.set()
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError("The mail engine supervisor did not stop")
        with self.guard:
            self._end_child(timeout=max(timeout / 2, 1.0))
        self.thread = None
        self.state = "stopped"

    # -- the loop --------------------------------------------------------------------------------------------------
    def _run(self):
        delay = self.backoff[0]
        while not self.stopping.is_set():
            began = time.monotonic()
            try:
                self._cycle()
            except Exception as problem:  # noqa: BLE001 - nothing here may end the loop; the next attempt follows the backoff
                LOGGER.warning("The mail engine stopped working (%s); starting it again", type(problem).__name__)
            finally:
                with self.guard:
                    self._end_child()
            if self.stopping.is_set():
                break
            delay = self.backoff[0] if time.monotonic() - began >= HEALTHY_RUN_SECONDS else min(delay * 2, self.backoff[1])
            self.state = "starting"
            self.stopping.wait(delay)

    def _cycle(self):
        directory = self._prepare()
        host, port = "127.0.0.1", free_port()
        admin, read, send = (secrets.token_urlsafe(32) for _ in range(3))
        environment = child_environment(self.environ if self.environ is not None else os.environ, host=host, port=port,
                                        admin=admin, read=read, send=send, database=directory / DATABASE_FILE)
        with self.guard:
            if self.stopping.is_set():
                return
            self.process = self._spawn(directory, environment)
        process = self.process
        if not self._wait_healthy(process, host, port):
            return
        files.write_private(directory, ENDPOINT_FILE, _json({"url": f"http://{host}:{port}", "token": admin, "pid": process.pid,
                                                           "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
        self.state = "running"
        self._hand_over()
        due = time.monotonic() + self.reconcile_seconds
        while not self.stopping.wait(0.5):
            if process.poll() is not None:
                return
            if time.monotonic() >= due:
                due = time.monotonic() + self.reconcile_seconds
                self._hand_over(missing_only=True)

    def _prepare(self) -> Path:
        directory = files.private_directory(engine_directory(self.paths))
        self._reap_orphan(directory)
        return directory

    def _spawn(self, directory, environment):
        logs = self.paths.instance_root / "logs" / "mail-engine"
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / "engine.log"
        if path.exists() and path.stat().st_size > LOG_LIMIT:
            os.replace(path, logs / "engine.log.1")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
        self.log = os.fdopen(descriptor, "ab", buffering=0)
        options = {}
        if sys.platform == "win32":
            options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:
            return self.popen(self.command, stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log, cwd=str(directory),
                              env=environment, close_fds=True, **options)
        except BaseException:
            self.log.close()
            self.log = None
            raise

    def _wait_healthy(self, process, host, port) -> bool:
        deadline = time.monotonic() + self.health_timeout
        while time.monotonic() < deadline and not self.stopping.is_set():
            if process.poll() is not None:
                return False
            try:
                # A short connect wait: Windows answers a loopback port nobody listens on only after about two seconds of
                # retries, which would hide a child that already died. A listening engine accepts at once.
                with httpx.Client(timeout=httpx.Timeout(2.0, connect=0.5), trust_env=False, follow_redirects=False) as client:
                    if client.get(f"http://{host}:{port}/health/live").status_code == 200:
                        return True
            except httpx.HTTPError:
                pass
            self.stopping.wait(0.2)
        return False

    # -- accounts --------------------------------------------------------------------------------------------------
    def _hand_over(self, *, missing_only=False):
        """Put every account the selection lists into the engine (``missing_only``: only those the engine does not have).
        A refusal for one account never stops the others, and no log line names an address or a credential."""
        engine = Engine(self.paths, transport=self.transport)
        try:
            wanted = self.selection.mail_accounts()
            held = {item.get("account_id") for item in engine.accounts()} if missing_only else set()
        except Exception:  # noqa: BLE001 - the next pass tries again
            return
        for account in wanted:
            identity = account.get("account_id") or account_id_for(account.get("address", ""))
            if identity in held:
                continue
            try:
                engine.put_account(account)
            except Exception as problem:  # noqa: BLE001 - one account's refusal is not the others'
                LOGGER.warning("The mail engine did not take a mail account (%s)", getattr(problem, "code", type(problem).__name__))

    # -- the child -------------------------------------------------------------------------------------------------
    def _end_child(self, *, timeout=5.0):
        """End the child and forget it: ask it to stop, then force it; remove the endpoint file when it is ours."""
        process, self.process = self.process, None
        if process is not None:
            if process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired as exc:
                        raise TimeoutError("The mail engine did not exit") from exc
                except OSError:
                    pass
            self._remove_endpoint(process.pid)
        if self.log is not None:
            self.log.close()
            self.log = None

    def _remove_endpoint(self, pid):
        directory = engine_directory(self.paths)
        try:
            raw = files.read_private(directory / ENDPOINT_FILE, max_bytes=4096)
            mine = bool(raw) and _json_load(raw).get("pid") == pid
        except Exception:  # noqa: BLE001 - an unreadable file is replaced at the next start
            mine = True
        if mine:
            try:
                files.remove_private(directory, ENDPOINT_FILE)
            except Exception:  # noqa: BLE001
                pass

    def _reap_orphan(self, directory):
        """An engine left by a service that was killed: end it when the old endpoint file names a live process whose
        command line shows the engine, so the new one is not shut out by its database lock."""
        try:
            raw = files.read_private(directory / ENDPOINT_FILE, max_bytes=4096)
            pid = _json_load(raw).get("pid") if raw else None
        except Exception:  # noqa: BLE001
            pid = None
        if type(pid) is int and pid > 1 and pid != os.getpid() and _looks_like_engine(pid):
            try:
                os.kill(pid, signal.SIGTERM)
                for _ in range(50):
                    time.sleep(0.1)
                    if not _looks_like_engine(pid):
                        break
                else:
                    os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            except OSError:
                pass
        try:
            files.remove_private(directory, ENDPOINT_FILE)
        except Exception:  # noqa: BLE001
            pass


def _json(value) -> bytes:
    return json.dumps(value, sort_keys=True).encode()


def _json_load(raw) -> dict:
    value = json.loads(raw)
    return value if isinstance(value, dict) else {}
