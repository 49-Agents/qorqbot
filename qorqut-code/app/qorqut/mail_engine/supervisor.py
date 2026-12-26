from __future__ import annotations

import contextlib
from dataclasses import dataclass
import importlib.util
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from typing import NamedTuple

import httpx

from qorqut_system import platform as families
from qorqut_system.supervised_process import (
    BirthState, ObservationUnavailable, ProcessBirth, launch_options, observe_birth, probe_lock)

from . import files, owner
from .client import ENDPOINT_FILE, Engine, account_id_for, engine_directory

LOGGER = logging.getLogger(__name__)

DATABASE_FILE = "engine.sqlite3"
LOCK_FILE = DATABASE_FILE + ".lock"
ENTRY = "qorqut.mail_engine.entry"
LOG_LIMIT = 2 * 1024 * 1024
BACKOFF_FIRST, BACKOFF_LAST, HEALTHY_RUN_SECONDS = 1.0, 60.0, 60.0
HEALTH_TIMEOUT, RECONCILE_SECONDS, RECOVERY_SECONDS = 30.0, 60.0, 15.0
# RESERVE: the most of ``stop()``'s time kept for killing the child and checking the engine.
SETTLE_SECONDS, RESERVE_SECONDS, POLL_SECONDS = 2.0, 5.0, 0.1
# Nothing else of this service's environment (tokens, keys, mail settings) reaches the child, except ``LC_*``.
INHERITED = frozenset((
    "PATH HOME USER LOGNAME LANG LANGUAGE TZ TMPDIR TEMP TMP SYSTEMROOT SYSTEMDRIVE WINDIR COMSPEC PATHEXT "
    "USERPROFILE APPDATA LOCALAPPDATA PROGRAMDATA PYTHONPATH PYTHONHOME VIRTUAL_ENV SSL_CERT_FILE SSL_CERT_DIR "
    "HTTP_PROXY HTTPS_PROXY NO_PROXY ALL_PROXY http_proxy https_proxy no_proxy all_proxy").split())

LAUNCH, ASK_TO_STOP, UNAVAILABLE = "launch", "ask_to_stop", "unavailable"
OWNER_LIVE, OWNER_GONE, OWNER_DIFFERENT, OWNER_UNREADABLE = "live", "gone", "different", "unreadable"
LOCK_MISSING, LOCK_FREE, LOCK_BUSY, LOCK_UNCHECKABLE = "missing", "free", "busy", "uncheckable"
REASON_DAMAGED = "mail is unavailable because the ownership record is damaged."
REASON_FOREIGN = "mail is unavailable because the ownership record belongs to another instance folder."
REASON_UNCONFIRMED = "mail is unavailable because ownership could not be confirmed."
_NOT_EXITED = "The mail engine did not exit"
_NOT_STOPPED = "The mail engine supervisor did not stop"


def child_environment(base, *, host, port, admin, read, send, database) -> dict:
    kept = {name: value for name, value in base.items() if name in INHERITED or name.startswith("LC_")}
    return kept | {"EMAIL_HOST": host, "EMAIL_PORT": str(port), "EMAIL_ADMIN_TOKEN": admin, "EMAIL_READ_TOKEN": read,
                   "EMAIL_SEND_TOKEN": send, "EMAIL_DATABASE": str(database), "PYTHONUNBUFFERED": "1"}


def free_port(host="127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


@dataclass(frozen=True)
class Facts:
    """``owner`` is an ``OWNER_*`` value for a valid record, else None; ``lock_same``: the record's lock is in place."""
    endpoint_present: bool
    record: str
    owner: str | None
    lock: str
    lock_same: bool
    last_launch: bool
    endpoint_same: bool
    windows: bool


def decide(facts: Facts) -> tuple[str, str | None]:
    broken = {owner.DAMAGED: REASON_DAMAGED, owner.FOREIGN: REASON_FOREIGN}.get(facts.record)
    if broken:
        return UNAVAILABLE, broken
    held = facts.lock == LOCK_BUSY
    if facts.lock == LOCK_UNCHECKABLE:
        clear = False
    elif facts.record == owner.ABSENT:
        clear = facts.lock == LOCK_FREE or (facts.lock == LOCK_MISSING and not facts.endpoint_present)
    elif facts.lock in (LOCK_FREE, LOCK_BUSY) and facts.lock_same:
        if held and facts.owner == OWNER_LIVE:
            return ASK_TO_STOP, None
        clear = not held and facts.owner != OWNER_LIVE
    else:
        gone = facts.owner == OWNER_GONE or (facts.owner == OWNER_DIFFERENT and not facts.windows)
        clear = not held and facts.last_launch and facts.endpoint_same and gone
    return (LAUNCH, None) if clear else (UNAVAILABLE, REASON_UNCONFIRMED)


def _owner_state(record):
    try:
        state = observe_birth(ProcessBirth(record["pid"], record["birth"]))
    except ObservationUnavailable:
        return OWNER_UNREADABLE
    return {BirthState.LIVE: OWNER_LIVE, BirthState.GONE: OWNER_GONE, BirthState.DIFFERENT: OWNER_DIFFERENT}[state]


def _read_endpoint(directory):
    try:
        raw = files.read_private(directory / ENDPOINT_FILE, max_bytes=4096)
    except Exception:
        return True, None
    return raw is not None, raw


def _same_endpoint(note, raw):
    try:
        value = json.loads(raw or b"")
    except ValueError:
        return False
    value = value if isinstance(value, dict) else {}
    return "url" in note and all(value.get(name) == note[name] for name in ("url", "pid", "started_at"))


def _watch_end(reader, gone):
    """EOF means every process of the launch ended. A Windows launcher may not pass the pipe on, so there EOF
    counts only after the engine wrote to it."""
    heard = families.family() != "windows"
    with contextlib.suppress(OSError), open(reader, "rb", buffering=0) as pipe:
        while pipe.read(1):
            heard = True
        if heard:
            gone.set()


class _Look(NamedTuple):
    facts: Facts
    record: dict | None
    note: dict | None
    endpoint: tuple


class MailEngine:
    """``command`` replaces the entry program (the launch token is appended); ``environ`` defaults to ``os.environ``."""

    def __init__(self, paths, selection, *, command=None, popen=subprocess.Popen, environ=None, transport=None,
                 health_timeout=HEALTH_TIMEOUT, reconcile_seconds=RECONCILE_SECONDS,
                 backoff=(BACKOFF_FIRST, BACKOFF_LAST), recovery_timeout=RECOVERY_SECONDS):
        self.paths, self.selection, self.popen, self.transport = paths, selection, popen, transport
        self.command = list(command) if command else [sys.executable, "-m", ENTRY]
        self.environ = environ
        self.health_timeout, self.reconcile_seconds, self.backoff = health_timeout, reconcile_seconds, backoff
        self.recovery_timeout = recovery_timeout
        self.process = self.log = self.thread = None
        self.launch = None
        self.gone = None  # event: every process of that launch has ended
        self.owned = None  # ownership record that engine wrote, once seen
        self.asked = None  # record of an engine asked to stop and not yet confirmed ended
        self.published = None
        self.relaunching = False  # this ``start()`` has already launched an engine
        self.until, self.reserve = None, 0.0  # monotonic deadline of ``stop()``, seconds of it held back for the end
        self.state = "stopped"  # stopped | starting | running | unavailable
        self.stopping = threading.Event()
        self.guard = threading.RLock()

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        with self.guard:
            if self.running():
                return
            self.until, self.relaunching = None, False
            self.stopping.clear()
            if importlib.util.find_spec("engine_email") is None and self.command[1:3] == ["-m", ENTRY]:
                self.state = "unavailable"
                LOGGER.warning("The mail engine is not installed in this runtime; it is not started")
                return
            self.state = "starting"
            self.thread = threading.Thread(target=self._run, name="mail-engine", daemon=True)
            self.thread.start()

    def stop(self, timeout=10):
        """``TimeoutError`` while the thread, the child or an engine that is ours may still run; its files then stay."""
        self.reserve = min(timeout / 3, RESERVE_SECONDS)
        self.until = time.monotonic() + timeout
        self.stopping.set()
        thread = self.thread if self.thread is not threading.current_thread() else None
        if thread is not None:
            thread.join(max(self._left() - self.reserve, 0))
        if not self.guard.acquire(timeout=max(self._left(), 0)):
            raise TimeoutError(_NOT_STOPPED)
        try:
            self._end_child()
        finally:
            self.guard.release()
        if thread is not None:
            thread.join(max(self._left(), 0))
            if thread.is_alive():
                raise TimeoutError(_NOT_STOPPED)
        self._confirm_ended()
        self.thread = None
        self.state = "stopped"

    def _left(self):
        return self.until - time.monotonic()

    def _pause(self):
        time.sleep(max(min(POLL_SECONDS, self._left()), 0))

    def _instance(self):
        return owner.instance_text(self.paths)

    def _run(self):
        delay = self.backoff[0]
        while not self.stopping.is_set():
            began, reason = time.monotonic(), None
            try:
                reason = self._cycle()
            except Exception as problem:
                LOGGER.warning("The mail engine stopped working (%s); starting it again", type(problem).__name__)
            try:
                with self.guard:
                    self._end_child()
            except TimeoutError:
                reason = REASON_UNCONFIRMED  # our own child did not end: nothing may take its place
            if self.stopping.is_set():
                return
            if reason is not None:
                self.state = "unavailable"
                LOGGER.warning(reason)
                return
            self._forget_endpoint()
            healthy = time.monotonic() - began >= HEALTHY_RUN_SECONDS
            delay = self.backoff[0] if healthy else min(delay * 2, self.backoff[1])
            self.state = "starting"
            self.stopping.wait(delay)

    def _cycle(self):
        directory = files.private_directory(engine_directory(self.paths))
        seen, reason = self._clear_the_way(directory)
        if reason is not None or self.stopping.is_set():
            return reason
        host, port = "127.0.0.1", free_port()
        admin, read, send = (secrets.token_urlsafe(32) for _ in range(3))
        environment = child_environment(os.environ if self.environ is None else self.environ, host=host, port=port,
                                        admin=admin, read=read, send=send, database=directory / DATABASE_FILE)
        with self.guard:
            if self.stopping.is_set():
                return None
            process = self.process = self._launch(directory, environment, seen.note)
        url = f"http://{host}:{port}"
        if not self._wait_healthy(process, url + "/health/live") or not self._publish(
                directory, seen.endpoint, {"url": url, "token": admin, "pid": process.pid, "started_at": owner.now()}):
            return None
        self.state = "running"
        self._hand_over()
        due = time.monotonic() + self.reconcile_seconds
        while not self.stopping.wait(0.5) and process.poll() is None:
            if time.monotonic() >= due:
                due = time.monotonic() + self.reconcile_seconds
                self._hand_over(missing_only=True)
        return None

    def _look(self, directory, remembered=None):
        """``remembered`` stands in for a record its engine removes as it ends. Never call while an engine of ours
        is starting: the probe holds a free lock for a moment."""
        instance = self._instance()
        endpoint = _read_endpoint(directory)
        kind, record = (owner.VALID, remembered) if remembered is not None else owner.read_owner(directory, instance)
        note = owner.read_launch(directory, instance)[1]
        state = None if record is None else _owner_state(record)
        same = False
        try:
            probe = probe_lock(directory, LOCK_FILE)
            lock = LOCK_FREE if probe.free else LOCK_BUSY
            same = record is not None and owner.lock_matches(record["lock"], directory=directory, name=LOCK_FILE,
                                                             identity=probe.identity)
        except FileNotFoundError:
            lock = LOCK_MISSING
        except ObservationUnavailable:
            lock = LOCK_UNCHECKABLE
        last = bool(record and note and note["launch"] == record["launch"])
        facts = Facts(endpoint_present=endpoint[0], record=kind, owner=state, lock=lock, lock_same=same,
                      last_launch=last, endpoint_same=last and (not endpoint[0] or _same_endpoint(note, endpoint[1])),
                      windows=families.family() == "windows")
        return _Look(facts, record, note, endpoint)

    def _clear_the_way(self, directory):
        """``(look, reason)``: asks a proved engine of ours to stop and gives a changing lock or process a moment."""
        began = time.monotonic()
        while True:
            seen = self._look(directory)
            if self.relaunching and (seen.note or {}).get("launch") != self.launch:
                return seen, REASON_UNCONFIRMED  # another supervisor launched here after this one
            action, reason = decide(seen.facts)
            if action == ASK_TO_STOP:
                if not self._ask_to_stop(directory, seen.record):
                    return seen, None if self.stopping.is_set() else REASON_UNCONFIRMED
                began = time.monotonic()
                continue
            if action == LAUNCH:
                if self.gone is None or self.gone.is_set():
                    return seen, None
                # Our engine may still be starting behind an ended launcher and not yet have written its record.
                reason, patience = REASON_UNCONFIRMED, self.recovery_timeout
            elif reason == REASON_UNCONFIRMED and (seen.facts.lock == LOCK_BUSY or seen.facts.owner == OWNER_LIVE):
                patience = SETTLE_SECONDS
            else:
                return seen, reason
            if time.monotonic() >= began + patience:
                return seen, reason
            if self.stopping.wait(POLL_SECONDS):
                return seen, None

    def _ask_to_stop(self, directory, record):
        with self.guard:
            if self.stopping.is_set():
                return False
            self._request(directory, record)
            self.asked = record
        end = time.monotonic() + self.recovery_timeout
        while not self._ended(directory, record):
            if self.stopping.is_set():
                return False
            if time.monotonic() >= end:
                self._withdraw(directory, record)
                return False
            self.stopping.wait(POLL_SECONDS)
        self._withdraw(directory, record)
        self.asked = None
        return True

    def _request(self, directory, record):
        owner.write_stop(directory, owner.stop_request(
            instance=record["instance"], launch=record["launch"], pid=record["pid"], birth=record["birth"]))

    def _withdraw(self, directory, record):
        request = owner.read_stop(directory, self._instance())[1]
        if request is not None and (request["launch"], request["pid"]) == (record["launch"], record["pid"]):
            with contextlib.suppress(Exception):  # it names one process birth, so it can stop no other engine
                owner.remove_stop(directory)

    def _ended(self, directory, record):
        return (_owner_state(record) in (OWNER_GONE, OWNER_DIFFERENT)
                and decide(self._look(directory, record).facts)[0] == LAUNCH)

    def _confirm_ended(self):
        directory = engine_directory(self.paths)
        while self.owned is None and self.launch is not None:
            over = self.gone.is_set()  # read before the record, which the engine may write in between
            record = owner.read_owner(directory, self._instance())[1]
            if record is not None and record["launch"] == self.launch:
                self.owned = record
            elif over:
                break
            elif self._left() <= 0:
                raise TimeoutError(_NOT_EXITED)
            else:
                self._pause()
        for record in filter(None, (self.owned, self.asked)):
            requested = False
            while not self._ended(directory, record):
                if not requested:
                    seen = self._look(directory)
                    if seen.record == record and decide(seen.facts)[0] == ASK_TO_STOP:
                        self._request(directory, record)
                        requested = True
                if self._left() <= 0:
                    self._withdraw(directory, record)
                    raise TimeoutError(_NOT_EXITED)
                self._pause()
            self._withdraw(directory, record)
        self._forget_endpoint()
        self.asked = self.owned = self.launch = self.gone = None

    def _publish(self, directory, before, endpoint):
        instance = self._instance()
        record, note = owner.read_owner(directory, instance)[1], owner.read_launch(directory, instance)[1]
        if not (record and note and record["launch"] == note["launch"] == self.launch):
            return False
        self.owned = record
        if _read_endpoint(directory) != before:
            return False
        owner.write_launch(directory, owner.published_note(
            note, url=endpoint["url"], pid=endpoint["pid"], started_at=endpoint["started_at"]))
        raw = files.encoded(endpoint)
        files.write_private(directory, ENDPOINT_FILE, raw)
        self.published = raw
        return True

    def _forget_endpoint(self):
        if self.published is None or self.owned is None:
            return
        directory = engine_directory(self.paths)
        with contextlib.suppress(Exception):
            if _read_endpoint(directory)[1] == self.published and self._ended(directory, self.owned):
                files.remove_private(directory, ENDPOINT_FILE)
                self.published = None

    def _hand_over(self, *, missing_only=False):
        engine = Engine(self.paths, transport=self.transport)
        try:
            wanted = self.selection.mail_accounts()
            held = {item.get("account_id") for item in engine.accounts()} if missing_only else set()
        except Exception:
            return
        for account in wanted:
            if (account.get("account_id") or account_id_for(account.get("address", ""))) in held:
                continue
            try:
                engine.put_account(account)
            except Exception as problem:
                LOGGER.warning("The mail engine did not take a mail account (%s)",
                               getattr(problem, "code", type(problem).__name__))

    def _launch(self, directory, environment, earlier):
        launch = secrets.token_hex(16)
        owner.write_launch(directory, owner.launch_note(instance=self._instance(), launch=launch))
        reader, writer = os.pipe()
        try:
            logs = self.paths.instance_root / "logs" / "mail-engine"
            logs.mkdir(parents=True, exist_ok=True)
            path = logs / "engine.log"
            if path.exists() and path.stat().st_size > LOG_LIMIT:
                os.replace(path, logs / "engine.log.1")
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
            self.log = os.fdopen(os.open(path, flags, 0o600), "ab", buffering=0)
            process = self.popen([*self.command, launch], stdin=writer, stdout=self.log, stderr=self.log,
                                 cwd=str(directory), env=environment, close_fds=True, **launch_options())
        except BaseException:
            os.close(reader)
            self._close_log()
            if earlier is None:
                owner.remove_launch(directory)
            else:
                owner.write_launch(directory, earlier)
            raise
        finally:
            os.close(writer)
        self.gone = threading.Event()
        threading.Thread(target=_watch_end, args=(reader, self.gone), name="mail-engine-end", daemon=True).start()
        self.launch, self.relaunching = launch, True
        self.owned = self.asked = self.published = None
        return process

    def _close_log(self):
        if self.log is not None:
            self.log.close()
            self.log = None

    def _wait_healthy(self, process, url):
        deadline = time.monotonic() + self.health_timeout
        # Short connect wait: Windows takes about two seconds to refuse a port, which would hide a dead child.
        with httpx.Client(timeout=httpx.Timeout(2.0, connect=0.5), trust_env=False, follow_redirects=False) as client:
            while time.monotonic() < deadline and not self.stopping.is_set() and process.poll() is None:
                with contextlib.suppress(httpx.HTTPError):
                    if client.get(url).status_code == 200:
                        return True
                self.stopping.wait(0.2)
        return False

    def _end_child(self):
        process = self.process
        if process is not None and process.poll() is None:
            for send, reserved in ((process.terminate, True), (process.kill, False)):
                with contextlib.suppress(OSError):
                    send()
                if self._wait_exit(process, reserved=reserved):
                    break
            else:
                raise TimeoutError(_NOT_EXITED)  # still ours: a later stop tries again
        self.process = None
        self._close_log()

    def _wait_exit(self, process, *, reserved):
        end = time.monotonic() + 5
        while process.poll() is None:
            limit = end if self.until is None else min(end, self.until - self.reserve * reserved)
            if time.monotonic() >= limit:
                return False
            time.sleep(0.02)
        return True
