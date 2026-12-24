"""Service ``mail_engine``: the email engine as a child process of this installation.

``MailEngine.start()`` returns at once and a thread does the work: run the engine (``entry``) on a free loopback port
with a fresh administration token, wait until ``/health/live`` answers, write ``<instance>/private/extensions/mail/endpoint.json``
(0600, atomic), hand the engine every account the selected extensions list (``ExtensionSet.mail_accounts``) and then watch
the child. A child that dies is started again after 1 s, then 2 s, 4 s ... up to 60 s between attempts (a child that ran for
a minute resets that), and its accounts are handed over again, because the engine keeps credentials in memory only.
``stop()`` ends the child and removes the endpoint file.

An engine left behind by a service that was killed is recovered only when it is proved to be this installation's own: its
ownership record (``owner``), its process and the lock it holds must all agree. It is then asked to stop and ends itself;
nothing here ever signals a process it did not start. The old endpoint file stays until the new engine is healthy. When
ownership cannot be proved nothing is started, stopped or changed, the state is ``unavailable`` with a fixed line in the log,
and only a new ``start()`` looks again.

The child gets only what it needs, never this service's environment: a small list of system variables (path, home, locale,
temporary folder, proxy and certificate settings, ``PYTHONPATH``), its own host, port, tokens and database path. The engine's
read and send tokens are random values nobody else is given (the engine requires them; this installation's engine has no
project mailboxes). No Fastmail value is ever set here: an installation that uses Fastmail through an engine of its own keeps
using that engine, and this one takes nothing over.

Linux, Mac and Windows: nothing here needs a Unix-only call. The child stays in this service's process group on Linux and Mac (so
an init system that ends the service ends the child too) and gets its own process group and no console window on Windows,
where it is ended with ``terminate``. The child this service sees can be a launcher whose own child is the engine, so the end
of the child is not taken for the end of the engine: ``stop()`` also checks the recorded engine and its lock. An engine whose
launcher ended before it wrote its record has nothing that names it yet. For that, every process of one launch inherits the
write end of a pipe as its standard input: the pipe closes when the last of them has ended. ``entry`` keeps it from every
program the engine starts. On Windows it depends on the launcher whether the engine gets the pipe at all, so there a closed pipe
counts only when the engine said through it that it has it; otherwise the end stays unconfirmed.
"""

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
BACKOFF_FIRST, BACKOFF_LAST = 1.0, 60.0
HEALTHY_RUN_SECONDS = 60.0
HEALTH_TIMEOUT = 30.0
RECONCILE_SECONDS = 60.0
# How long an engine that was asked to stop may take, how long to watch a lock or a process that is just changing, and how
# much of the time ``stop()`` has is kept for ending the child by force and for checking the engine.
RECOVERY_SECONDS, SETTLE_SECONDS, RESERVE_SECONDS = 15.0, 2.0, 5.0
POLL_SECONDS = 0.1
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


# -- the decision ----------------------------------------------------------------------------------------------------
# The supervisor reads the endpoint file, the ownership record, the launch note, the lock and the recorded process, turns
# them into one ``Facts`` value and asks ``decide`` what to do. ``decide`` reads nothing, starts nothing and ends nothing,
# so the whole table of cases is a loop in its test.
LAUNCH = "launch"
ASK_TO_STOP = "ask_to_stop"
UNAVAILABLE = "unavailable"

OWNER_LIVE = "live"
OWNER_GONE = "gone"
OWNER_DIFFERENT = "different"          # another process has its id now; after a restart of the computer too
OWNER_UNREADABLE = "unreadable"

LOCK_MISSING = "missing"
LOCK_FREE = "free"
LOCK_BUSY = "busy"
LOCK_UNCHECKABLE = "uncheckable"

REASON_DAMAGED = "mail is unavailable because the ownership record is damaged."
REASON_FOREIGN = "mail is unavailable because the ownership record belongs to another instance folder."
REASON_UNCONFIRMED = "mail is unavailable because ownership could not be confirmed."


@dataclass(frozen=True)
class Facts:
    """Everything ``decide`` may look at. ``owner`` is one of the four owner values for a ``VALID`` record and ``None``
    otherwise; ``lock_same`` says the record's own lock is the file now in place."""
    endpoint_present: bool
    record: str
    owner: str | None
    lock: str
    lock_same: bool
    last_launch: bool
    endpoint_same: bool
    windows: bool


def decide(facts: Facts) -> tuple[str, str | None]:
    """The one action for ``facts`` and, when it is ``UNAVAILABLE``, the fixed reason.

    ``ASK_TO_STOP`` names a proved engine: a ``VALID`` record whose engine is ``LIVE`` and whose lock is ``BUSY`` and
    still the same file. A broken record is the reason whenever there is one, whatever the lock shows. ``LAUNCH``
    never appears with a ``BUSY`` or ``UNCHECKABLE`` lock, and a ``LIVE`` engine is never replaced under its own lock."""
    if facts.record in {owner.DAMAGED, owner.FOREIGN}:
        return UNAVAILABLE, REASON_DAMAGED if facts.record == owner.DAMAGED else REASON_FOREIGN
    if facts.lock == LOCK_UNCHECKABLE:
        return UNAVAILABLE, REASON_UNCONFIRMED
    if facts.record == owner.ABSENT:
        if facts.lock == LOCK_FREE or (facts.lock == LOCK_MISSING and not facts.endpoint_present):
            return LAUNCH, None
        return UNAVAILABLE, REASON_UNCONFIRMED
    if facts.lock in {LOCK_FREE, LOCK_BUSY} and facts.lock_same:
        if facts.lock == LOCK_BUSY:
            return (ASK_TO_STOP, None) if facts.owner == OWNER_LIVE else (UNAVAILABLE, REASON_UNCONFIRMED)
        if facts.owner == OWNER_LIVE:
            return UNAVAILABLE, REASON_UNCONFIRMED
        return LAUNCH, None
    if facts.lock == LOCK_BUSY:
        return UNAVAILABLE, REASON_UNCONFIRMED
    confirmed_gone = facts.owner == OWNER_GONE or (not facts.windows and facts.owner == OWNER_DIFFERENT)
    if facts.last_launch and facts.endpoint_same and confirmed_gone:
        return LAUNCH, None
    return UNAVAILABLE, REASON_UNCONFIRMED


@dataclass(frozen=True)
class Evidence:
    """What one look at the private files, the lock and the recorded process found."""
    facts: Facts
    record: dict | None             # the ownership record when it is ``VALID``
    note: dict | None               # the launch note when it is ``VALID``
    endpoint: tuple                 # ``_read_endpoint``


class MailEngine:
    """``MailEngine(paths, selection, *, command=None, popen=subprocess.Popen, environ=None, transport=None)``.

    ``paths`` is the instance's ``InstancePaths``; ``selection`` the ``ExtensionSet`` whose ``mail_accounts()`` are handed
    over. ``command`` replaces ``[sys.executable, "-m", "qorqut.mail_engine.entry"]`` (tests); every start adds its launch token
    as the last argument. ``environ`` is the environment the child's inherited part is taken from (default ``os.environ``);
    ``transport`` an ``httpx`` transport for the client calls (tests)."""

    def __init__(self, paths, selection, *, command=None, popen=subprocess.Popen, environ=None, transport=None,
                 health_timeout=HEALTH_TIMEOUT, reconcile_seconds=RECONCILE_SECONDS, backoff=(BACKOFF_FIRST, BACKOFF_LAST),
                 recovery_timeout=RECOVERY_SECONDS):
        self.paths, self.selection, self.popen, self.transport = paths, selection, popen, transport
        self.command = list(command) if command else [sys.executable, "-m", ENTRY]
        self.environ = environ
        self.health_timeout, self.reconcile_seconds, self.backoff = health_timeout, reconcile_seconds, backoff
        self.recovery_timeout = recovery_timeout
        self.process = self.log = self.thread = None
        self.launch = None              # the token of the last engine this supervisor started
        self.gone = None                # the event that says every process of that launch has ended
        self.owned = None               # the ownership record that engine wrote, once it was seen
        self.asked = None               # the ownership record of an engine that was asked to stop and is not confirmed ended
        self.published = None           # the endpoint file this supervisor wrote, as bytes
        self.relaunching = False        # whether this ``start()`` already started an engine
        self.until, self.reserve = None, 0.0    # when ``stop()`` must be done, and how much of that is kept for the end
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
            self.until, self.relaunching = None, False
            self.stopping.clear()
            if importlib.util.find_spec("engine_email") is None and self.command[1:3] == ["-m", ENTRY]:
                # A runtime built without the engine: stay quiet, restart nothing, answer every client call as unavailable.
                self.state = "unavailable"
                LOGGER.warning("The mail engine is not installed in this runtime; it is not started")
                return
            self.state = "starting"
            self.thread = threading.Thread(target=self._run, name="mail-engine", daemon=True)
            self.thread.start()

    def stop(self, timeout=10):
        """End the child, confirm that the engine ended and let its lock go, and remove the endpoint file, all within
        ``timeout`` seconds. Raises ``TimeoutError`` when the thread, the child or an engine that is ours or was asked to
        stop may still be running (the lifetime then does not count the service as stopped); the private files then stay. An
        engine whose ownership was uncertain was never asked, and is left alone."""
        self.reserve = min(timeout / 3, RESERVE_SECONDS)
        self.until = time.monotonic() + timeout
        self.stopping.set()
        thread = self.thread if self.thread is not threading.current_thread() else None
        if thread is not None:
            thread.join(max(self._left() - self.reserve, 0))
        if not self.guard.acquire(timeout=max(self._left(), 0)):
            raise TimeoutError("The mail engine supervisor did not stop")
        try:
            self._end_child()               # the thread did it already, unless it is held up somewhere
        finally:
            self.guard.release()
        if thread is not None:
            thread.join(max(self._left(), 0))
            if thread.is_alive():
                raise TimeoutError("The mail engine supervisor did not stop")
        self._confirm_ended()
        self.thread = None
        self.state = "stopped"

    def _left(self) -> float:
        return self.until - time.monotonic()

    # -- the loop --------------------------------------------------------------------------------------------------
    def _run(self):
        delay = self.backoff[0]
        while not self.stopping.is_set():
            began = time.monotonic()
            reason = None
            try:
                reason = self._cycle()
            except Exception as problem:  # noqa: BLE001 - nothing here may end the loop; the next attempt follows the backoff
                LOGGER.warning("The mail engine stopped working (%s); starting it again", type(problem).__name__)
            try:
                with self.guard:
                    self._end_child()
            except TimeoutError:
                reason = REASON_UNCONFIRMED         # our own child did not end, so nothing may take its place
            if self.stopping.is_set():
                break
            if reason is not None:
                self.state = "unavailable"
                LOGGER.warning(reason)
                return
            self._forget_endpoint()
            delay = self.backoff[0] if time.monotonic() - began >= HEALTHY_RUN_SECONDS else min(delay * 2, self.backoff[1])
            self.state = "starting"
            self.stopping.wait(delay)

    def _cycle(self) -> str | None:
        """One engine from its start to its end. Returns the reason when nothing may be started."""
        directory = files.private_directory(engine_directory(self.paths))
        evidence, reason = self._clear_the_way(directory)
        if reason is not None or self.stopping.is_set():
            return reason
        host, port = "127.0.0.1", free_port()
        admin, read, send = (secrets.token_urlsafe(32) for _ in range(3))
        environment = child_environment(self.environ if self.environ is not None else os.environ, host=host, port=port,
                                        admin=admin, read=read, send=send, database=directory / DATABASE_FILE)
        with self.guard:
            if self.stopping.is_set():
                return None
            process = self.process = self._launch(directory, environment, evidence.note)
        if not self._wait_healthy(process, host, port) or not self._publish(directory, evidence, {
                "url": f"http://{host}:{port}", "token": admin, "pid": process.pid, "started_at": owner.now()}):
            return None
        self.state = "running"
        self._hand_over()
        due = time.monotonic() + self.reconcile_seconds
        while not self.stopping.wait(0.5):
            if process.poll() is not None:
                return None
            if time.monotonic() >= due:
                due = time.monotonic() + self.reconcile_seconds
                self._hand_over(missing_only=True)
        return None

    # -- what is there before a start ------------------------------------------------------------------------------
    def _look(self, directory, remembered=None) -> Evidence:
        """Read the private files, the recorded process and the lock. ``remembered`` is the record of an engine this
        supervisor knows; it stands in for the file, which that engine removes at its end. Never call this while an engine of
        ours is starting: a free lock is held for a moment to see that it is free."""
        instance = owner.instance_text(self.paths)
        endpoint = _read_endpoint(directory)
        kind, record = (owner.VALID, remembered) if remembered is not None else owner.read_owner(directory, instance)
        note = owner.read_launch(directory, instance)[1]
        state = _owner_state(record) if record is not None else None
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
        last = record is not None and note is not None and note["launch"] == record["launch"]
        facts = Facts(endpoint_present=endpoint[0], record=kind, owner=state, lock=lock, lock_same=same, last_launch=last,
                      endpoint_same=last and (not endpoint[0] or _same_endpoint(note, endpoint[1])),
                      windows=families.family() == "windows")
        return Evidence(facts, record, note, endpoint)

    def _clear_the_way(self, directory) -> tuple[Evidence, str | None]:
        """Look, and ask an engine that is proved ours to stop. Returns the last look, and the reason when nothing may be
        started. A lock or a process that is just changing hands gets a moment; nothing is started or stopped meanwhile."""
        began = time.monotonic()
        while True:
            evidence = self._look(directory)
            if self.relaunching and (evidence.note is None or evidence.note["launch"] != self.launch):
                return evidence, REASON_UNCONFIRMED         # another supervisor started an engine here after this one
            action, reason = decide(evidence.facts)
            if action == ASK_TO_STOP:
                if self._ask_to_stop(directory, evidence.record):
                    began = time.monotonic()
                    continue                                # look again: the way is free only when the evidence says so
                return evidence, None if self.stopping.is_set() else REASON_UNCONFIRMED
            if action == LAUNCH and self.gone is not None and not self.gone.is_set():
                # An engine of ours may still be starting behind a launcher that ended: it gets the time to write its record.
                if time.monotonic() >= began + self.recovery_timeout:
                    return evidence, REASON_UNCONFIRMED
            elif action == LAUNCH or reason != REASON_UNCONFIRMED or time.monotonic() >= began + SETTLE_SECONDS or not (
                    evidence.facts.lock == LOCK_BUSY or evidence.facts.owner == OWNER_LIVE):
                return evidence, reason
            if self.stopping.wait(POLL_SECONDS):
                return evidence, None

    # -- an engine that is asked to stop ---------------------------------------------------------------------------
    def _ask_to_stop(self, directory, record) -> bool:
        """Ask the engine ``record`` names to stop, and whether it was confirmed ended in time. When this service is being
        stopped meanwhile, ``stop()`` goes on waiting for it."""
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
        owner.write_stop(directory, owner.stop_request(instance=record["instance"], launch=record["launch"], pid=record["pid"],
                                                       birth=record["birth"]))

    def _withdraw(self, directory, record):
        """Take our stop request for ``record`` back, so that it never reaches a later look at this folder."""
        request = owner.read_stop(directory, owner.instance_text(self.paths))[1]
        if request is not None and (request["launch"], request["pid"]) == (record["launch"], record["pid"]):
            try:
                owner.remove_stop(directory)
            except Exception:  # noqa: BLE001 - it names one process birth, so it can stop no other engine
                pass

    def _ended(self, directory, record) -> bool:
        """Whether the engine ``record`` names is confirmed ended and the lock it held is confirmed free."""
        return (_owner_state(record) in {OWNER_GONE, OWNER_DIFFERENT}
                and decide(self._look(directory, record).facts)[0] == LAUNCH)

    def _confirm_ended(self):
        """For ``stop()``: the engine this supervisor started, and one it asked to stop, must be confirmed ended. One that
        still runs behind a launcher is asked now. ``TimeoutError`` when the time is over, and the files then stay."""
        directory = engine_directory(self.paths)
        while self.owned is None and self.launch is not None:
            over = self.gone.is_set()       # before the look at the record, which the engine may write in between
            record = owner.read_owner(directory, owner.instance_text(self.paths))[1]
            if record is not None and record["launch"] == self.launch:
                self.owned = record         # it took its lock and never became healthy
            elif over:
                break
            elif self._left() <= 0:
                raise TimeoutError("The mail engine did not exit")
            else:
                time.sleep(min(POLL_SECONDS, max(self._left(), 0)))
        for record in (self.owned, self.asked):
            if record is None:
                continue
            requested = False
            while not self._ended(directory, record):
                if not requested:
                    evidence = self._look(directory)
                    if evidence.record == record and decide(evidence.facts)[0] == ASK_TO_STOP:
                        self._request(directory, record)
                        requested = True
                if self._left() <= 0:
                    self._withdraw(directory, record)
                    raise TimeoutError("The mail engine did not exit")
                time.sleep(min(POLL_SECONDS, max(self._left(), 0)))
            self._withdraw(directory, record)
        self._forget_endpoint()
        self.asked = self.owned = self.launch = self.gone = None

    # -- the endpoint file -----------------------------------------------------------------------------------------
    def _publish(self, directory, evidence, endpoint) -> bool:
        """Write the endpoint file of our healthy engine, unless the engine is not proved ours or another start wrote
        its own launch note or endpoint since ``evidence``."""
        instance = owner.instance_text(self.paths)
        record, note = owner.read_owner(directory, instance)[1], owner.read_launch(directory, instance)[1]
        if record is None or record["launch"] != self.launch or note is None or note["launch"] != self.launch:
            return False
        self.owned = record
        if _read_endpoint(directory) != evidence.endpoint:
            return False
        owner.write_launch(directory, owner.published_note(note, **{name: endpoint[name] for name in ("url", "pid", "started_at")}))
        raw = _json(endpoint)
        files.write_private(directory, ENDPOINT_FILE, raw)
        self.published = raw
        return True

    def _forget_endpoint(self):
        """Remove the endpoint file this supervisor wrote once its engine is confirmed ended. Any other one stays."""
        if self.published is None or self.owned is None:
            return
        directory = engine_directory(self.paths)
        try:
            if _read_endpoint(directory)[1] == self.published and self._ended(directory, self.owned):
                files.remove_private(directory, ENDPOINT_FILE)
                self.published = None
        except Exception:  # noqa: BLE001 - the next start looks at it again
            pass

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
    def _launch(self, directory, environment, earlier):
        """Note the launch, then start the engine. When the child cannot be started at all the earlier note comes back."""
        launch = secrets.token_hex(16)
        owner.write_launch(directory, owner.launch_note(instance=owner.instance_text(self.paths), launch=launch))
        reader, writer = os.pipe()
        try:
            process = self._spawn(directory, environment, launch, writer)
        except BaseException:
            os.close(reader)
            if earlier is not None:
                owner.write_launch(directory, earlier)
            else:
                owner.remove_launch(directory)
            raise
        finally:
            os.close(writer)
        self.gone = threading.Event()
        threading.Thread(target=_watch_end, args=(reader, self.gone), name="mail-engine-end", daemon=True).start()
        self.launch, self.relaunching = launch, True
        self.owned = self.asked = self.published = None
        return process

    def _spawn(self, directory, environment, launch, writer):
        logs = self.paths.instance_root / "logs" / "mail-engine"
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / "engine.log"
        if path.exists() and path.stat().st_size > LOG_LIMIT:
            os.replace(path, logs / "engine.log.1")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
        self.log = os.fdopen(descriptor, "ab", buffering=0)
        try:
            return self.popen([*self.command, launch], stdin=writer, stdout=self.log, stderr=self.log,
                              cwd=str(directory), env=environment, close_fds=True, **launch_options())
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

    def _end_child(self):
        """End the child and forget it: ask it to stop, then force it. ``stop()`` shortens both waits to what it has left."""
        process = self.process
        if process is not None and process.poll() is None:
            with contextlib.suppress(OSError):
                process.terminate()
            if not self._wait_exit(process, time.monotonic() + 5, reserved=True):
                with contextlib.suppress(OSError):
                    process.kill()
                if not self._wait_exit(process, time.monotonic() + 5, reserved=False):
                    raise TimeoutError("The mail engine did not exit")      # still ours: a later stop tries again
        self.process = None
        if self.log is not None:
            self.log.close()
            self.log = None

    def _wait_exit(self, process, end, *, reserved) -> bool:
        """Wait for the child until ``end``, or for as long as ``stop()`` allows when that is shorter."""
        while process.poll() is None:
            until = self.until
            limit = end if until is None else min(end, until - self.reserve if reserved else until)
            if time.monotonic() >= limit:
                return False
            time.sleep(0.02)
        return True


def _watch_end(reader, gone):
    """Set ``gone`` when no process of the launch holds the other end of the pipe any more. A pipe that cannot be read says
    nothing, and on Windows neither does one that closed before the engine itself wrote to it."""
    engine_has_it = families.family() != "windows"
    try:
        while os.read(reader, 1):
            engine_has_it = True
        if engine_has_it:
            gone.set()
    except OSError:
        pass
    finally:
        os.close(reader)


def _owner_state(record) -> str:
    """What became of the process an ownership record names."""
    try:
        return {BirthState.LIVE: OWNER_LIVE, BirthState.GONE: OWNER_GONE,
                BirthState.DIFFERENT: OWNER_DIFFERENT}[observe_birth(ProcessBirth(record["pid"], record["birth"]))]
    except ObservationUnavailable:
        return OWNER_UNREADABLE


def _read_endpoint(directory) -> tuple:
    """``(whether the endpoint file is there, its bytes)``; no bytes when it is missing or cannot be read."""
    try:
        raw = files.read_private(directory / ENDPOINT_FILE, max_bytes=4096)
    except Exception:  # noqa: BLE001 - it is there and cannot be read
        return True, None
    return raw is not None, raw


def _same_endpoint(note, raw) -> bool:
    """Whether an endpoint file is the one a published launch note describes."""
    try:
        value = _json_load(raw or b"")
    except ValueError:
        return False
    return "url" in note and all(value.get(name) == note[name] for name in ("url", "pid", "started_at"))


def _json(value) -> bytes:
    return json.dumps(value, sort_keys=True).encode()


def _json_load(raw) -> dict:
    value = json.loads(raw)
    return value if isinstance(value, dict) else {}
