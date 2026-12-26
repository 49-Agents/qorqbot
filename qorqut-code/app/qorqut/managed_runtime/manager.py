from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from qorqut import account_state, agent_cli_launch
from qorqut_operations.contracts import DomainError
from qorqut_system import locks

from . import account_errors, clients as table, mode as runtime_mode, models, options as launch_options
from . import session_models, session_timing, state as layout
from .client import HostUnavailable

OPEN_TIMEOUT = 45.0
POLL_INTERVAL = 0.25
MAX_CONCURRENT_OPENS = 4
IDLE_SECONDS = 900
STAGED_SECONDS = 600
MAX_STAGED = 16
INPUT_TEXT_LIMIT = 20000        # characters of a tool input that a permission card shows
VIEW_SECONDS = 5.0              # a view older than this is read again before it is shown
ACTIVITY_INTERVAL = 1.0
MAX_BUFFERED_EVENTS = 1000
WORKING = ("working", "blocked")

CLOSED_VIEW = {
    "open": False, "state": "closed", "phase": None, "activity": None, "turn_started_at": None, "can_stop": False,
    "pending": [], "last_turn_status": None, "turn_error": None, "turn_error_kind": None, "turn_error_resets_at": None,
    "turn_error_resets_text": None, "turn_finished_at": None, "provider": None, "session_id": None, "closed_reason": None,
    "closed_text": None, "usage": None,
}
NORMAL_ENDS = ("requested", "after_turn", "idle", "signal", "claude_ended")
END_TEXT = {
    "claude_exited": "{client} stopped unexpectedly. Send a message to start the session again.",
    "host_gone": "The session stopped unexpectedly. Send a message to start it again.",
    "host_error": "The session stopped because of an internal error. Send a message to start it again.",
    "resume_failed": "The earlier conversation could not be continued. Send a message to start it again, or start a new conversation.",
    "driver_unavailable": "{client} could not be started. Check that it is installed and signed in under Settings > Agents, "
                          "then send a message.",
    "invalid_launch": "The session could not be started. Send a message to try again.",
}

# Code and message of the errors that are raised in more than one place.
_NOT_READY = ("open_timeout", "The session did not become ready in time")
_OPENING = ("session_opening", "A session is being opened for this agent; try again in a moment")
_UNVERIFIED = ("host_unverified", "A session of this agent could not be verified")
_NOT_RESUMED = ("resume_failed", "The selected conversation could not be resumed, so no session was opened")


class ManagedError(DomainError):
    pass


class HostUnverified(Exception):
    """A process claims to be this agent's host and is not proven to be: it is left alone and sent nothing."""


class Host:
    """``client`` is None while the host is still starting."""

    def __init__(self, agent_id, record, client):
        self.agent_id = agent_id
        self.record = {**(record or {})}
        self.client = client

    @property
    def state(self):
        return self.record.get("state")

    @property
    def identity(self):
        return identity_of(self.agent_id, self.record)


def is_host_error(error) -> bool:
    return isinstance(error, (HostUnavailable, OSError))


def is_timeout(error) -> bool:
    """A timeout leaves open whether the host took the request; any other host error is a lost connection."""
    return isinstance(error, TimeoutError) or getattr(error, "reason", None) == "timeout"


def managed_of(runtime):
    found = getattr(runtime, "managed_runtime", None)
    return getattr(getattr(runtime, "native_chat", None), "managed", None) if found is None else found


def _dict(value):
    return value if isinstance(value, dict) else {}


def _client_of(record):
    client = record.get("client")
    return client if table.known(client) else table.CLAUDE


def identity_of(agent_id, record):
    def ticks(who):
        identity = record.get(who)
        return layout.process_ticks(identity) if isinstance(identity, str) and ":" in identity else None

    pid, started = record.get("host_pid"), ticks("host_identity")
    return {"agent_id": agent_id, "provider": _client_of(record), "conversation_id": record.get("session_id"),
            "pid": record.get("claude_pid"), "started": ticks("claude_identity"),
            "owner": f"host:{pid}:{started}" if pid and started else None, "host_pid": pid, "host_started": started,
            **{name: record.get(name) for name in ("instance", "state", "transcript_path")}}


def _words(value):
    return isinstance(value, str) and bool(value.strip())


def _pending_item(item):
    given = item.get("input")
    text = summary = "" if given is None else given
    if isinstance(given, dict):
        told = [given[key] for key in ("command", "file_path", "path", "url", "pattern", "description") if _words(given.get(key))]
        summary = told[0] if told else json.dumps(given, sort_keys=True, default=str)
        text = given["command"] if _words(given.get("command")) else given
    if not isinstance(text, str):
        text = json.dumps(text, indent=2, ensure_ascii=False, default=str)
    summary = " ".join(str(summary).split())
    reason, blocked = (item[key].strip()[:limit] if _words(item.get(key)) else None
                       for key, limit in (("decision_reason", 600), ("blocked_path", 1000)))
    return {"request_id": str(item["request_id"]), "kind": item.get("kind") or "permission", "tool": item.get("tool"),
            "input_summary": summary if len(summary) <= 240 else summary[:239] + "…",
            "input": given if len(json.dumps(given, default=str)) <= INPUT_TEXT_LIMIT else None,
            "input_text": text[:INPUT_TEXT_LIMIT],
            "input_truncated": bool(item.get("input_truncated")) or len(text) > INPUT_TEXT_LIMIT,
            "decision_reason": reason, "blocked_path": blocked,
            "questions": item["questions"] if isinstance(item.get("questions"), list) else []}


def _view(record, status):
    """What Chat shows of an open session: the host's ``status`` over its ``record``."""
    status = _dict(status)
    state, session = (status.get(key, record.get(key)) for key in ("state", "session_id"))
    phase = status.get("phase") or ("starting" if state == "starting" else "idle")
    last, usage, pending = _dict(status.get("last_turn")), _dict(status.get("usage")), status.get("pending")
    label = account_errors.label_of(last, _client_of(record)) or {}
    failed = last.get("status") == "error" and isinstance(last.get("error"), str)
    counts = {key: usage.get(key) for key in ("tokens", "window")}
    return {
        **CLOSED_VIEW, "open": True, "state": state, "phase": phase, "can_stop": phase in WORKING,
        **{key: status.get(key) for key in ("activity", "turn_started_at", "last_turn_status", "last_activity_at", "background")},
        "pending": [_pending_item(item) for item in (pending if isinstance(pending, list) else ())
                    if isinstance(item, dict) and item.get("request_id")],
        "turn_error": " ".join(last["error"].split())[:300] or None if failed else None,
        **{"turn_error_" + key: label.get(key) for key in ("kind", "resets_at", "resets_text")},
        "turn_finished_at": last["finished_at"] if isinstance(last.get("finished_at"), str) else None,
        "provider": _client_of(record), "session_id": session,
        "usage": counts if all(type(count) is int and count > 0 for count in counts.values()) else None,
        "answered_at": usage.get("at"), "turn_only_dropped": _only_dropped(last),
    }


def view_of(host, status):
    return _view(host.record, status)


def _only_dropped(last):
    """Whether the host's last turn ended well with nothing but messages its client dropped: no model answered in it."""
    outcomes = last.get("outcomes")
    return last.get("status") == "completed" and isinstance(outcomes, dict) and set(outcomes.values()) == {"dropped"}


def feed_account_state(agent_id, view):
    """Tells the whole product of this agent's usage limit, and that a running turn is being answered. Messages that were only
    dropped say nothing about the account."""
    if view.get("provider") and view.get("last_turn_status") and not view.get("turn_only_dropped"):
        account_state.observe_turn(*map(view.get, (
            "provider", "turn_error_kind", "turn_error_resets_at", "turn_error_resets_text", "turn_finished_at",
            "last_turn_status")), agent_id=agent_id)
    if view.get("phase") in WORKING:
        account_state.working(agent_id, view.get("turn_started_at"), view.get("answered_at"))


def _without_activity(view):
    return view["open"], view["phase"], [item["request_id"] for item in view["pending"]]


def _shown(view):
    return _without_activity(view), *map(view.get, ("activity", "closed_reason", "turn_error", "turn_error_kind", "usage"))


def _digest(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass
class _Known:
    """What is remembered of one agent; times are on the runtime's clock."""

    view: dict | None = None
    read_at: float = -1e9
    activity_at: float = -1e9
    owner: str | None = None        # the host whose events ``cursor`` counts
    cursor: int = 0
    events: deque = field(default_factory=lambda: deque(maxlen=MAX_BUFFERED_EVENTS))
    staged: dict = field(default_factory=dict)      # digest of a text -> (its uuid, when that is forgotten)


class ManagedRuntime:
    """What the service holds of managed agents. Their hosts are processes of their own and outlive it."""

    def __init__(self, runtime, *, launcher=None, prepare=None, resume=None, executable=None, clock=time.monotonic,
                 sleep=time.sleep, idle_seconds=IDLE_SECONDS, max_opens=MAX_CONCURRENT_OPENS, ready=None, client_state=None,
                 session_row=None):
        """``runtime`` has ``paths``, ``database``, ``managed_launch`` and ``compaction``. ``client_state()`` gives the state of
        each client; with ``ready(client)`` alone nothing is checked before an open."""
        self._runtime = runtime
        self.paths = getattr(runtime, "paths", None)
        self._launcher, self._executable = launcher, executable
        self._prepare_override, self._resume_override = prepare, resume
        self._ready, self._client_state, self._session_row_source = ready, client_state, session_row
        self._clock, self._sleep, self._idle = clock, sleep, idle_seconds
        self._timing = session_timing.StartTiming(lambda agent_id: (self._session_row(agent_id) or {}).get("started_at"))
        self._guard = threading.RLock()
        self._agents = defaultdict(_Known)
        self._flights: dict[str, threading.Lock] = {}
        self._slots = threading.BoundedSemaphore(max_opens)

    def start(self):
        """Nothing to do: an owner's message opens a host, and one that already runs is found when it is asked for."""

    def stop(self):
        with self._guard:
            self._agents.clear()

    def forget(self, agent_id):
        with self._guard:
            if agent_id in self._flights and not self._flights[agent_id].locked():
                del self._flights[agent_id]
            self._agents.pop(agent_id, None)

    # Finding hosts

    def _launcher_for(self):
        if self._launcher is None:
            try:
                from . import launcher
            except Exception as error:
                raise ManagedError("managed_unavailable", "The managed session launcher is not available") from error
            self._launcher = launcher
        return self._launcher

    def _state_dir(self, agent_id) -> Path:
        return layout.agent_state(self.paths, agent_id)

    @staticmethod
    def _record(found) -> dict:
        resumed = _dict(getattr(found, "hello", None)).get("resumed")
        names = ("host_pid", "host_identity", "state", "session_id", "transcript_path", "claude_pid", "claude_identity",
                 "instance", "agent_id")
        return {**{name: getattr(found, name) for name in names}, "client": getattr(found, "agent_client", None),
                "resumed": resumed if isinstance(resumed, bool) else None}

    def handle(self, agent_id):
        """The agent's ``Host``, or None when none runs. Raises HostUnverified."""
        try:
            folder = self._state_dir(agent_id)
            seen = self._launcher_for().inspect_host(folder)
            if seen.status == "running":
                return Host(agent_id, self._record(seen.host), seen.host.client())
            if seen.status == "starting":
                return Host(agent_id, {**(layout.read_host(folder) or {}), "state": "starting"}, None)
        except ManagedError:
            raise
        except Exception as error:
            raise HostUnverified(agent_id) from error
        if seen.status == "unverified":
            raise HostUnverified(agent_id)
        return None

    def _host(self, agent_id):
        try:
            return self.handle(agent_id)
        except HostUnverified:
            raise ManagedError(*_UNVERIFIED, retryable=True) from None

    def identity(self, agent_id):
        try:
            host = self.handle(agent_id)
        except (HostUnverified, ManagedError):
            return None
        return host and host.identity

    def verify(self, profile, marker):
        """``{"transport", "owner"}`` when the hook ``marker`` (``pid``, ``session_id``) is of a process below the agent's
        verified host, else None."""
        agent_id = _dict(profile).get("agent_id")
        try:
            host = self.handle(agent_id) if agent_id else None
            if host is None or host.state not in layout.LIVE_STATES:
                return None
            identity, pid = host.identity, int(marker["pid"])
            if identity["conversation_id"] not in (None, "", _dict(marker).get("session_id")):
                return None
            below = pid != identity["host_pid"] and layout.descends_from(pid, identity["host_pid"])
        except (HostUnverified, ManagedError, KeyError, TypeError, ValueError, OSError):
            return None
        return {"transport": "managed", "owner": identity["owner"]} if below and identity["owner"] else None

    def running_hosts(self) -> list:
        try:
            found = self._launcher_for().running_hosts(layout.state_root(self.paths))
        except Exception:
            return []
        return [{"agent_id": agent_id, **{name: getattr(host, name) for name in ("state", "host_pid", "session_id", "instance")}}
                for agent_id, host in sorted(found.items())]

    # What Chat shows

    def snapshot(self, agent_id) -> dict:
        with self._guard:
            known = self._agents[agent_id]
            fresh = known.view is not None and self._clock() - known.read_at <= VIEW_SECONDS
        if not fresh:
            self.refresh(agent_id)
        with self._guard:
            return {**(self._agents[agent_id].view or CLOSED_VIEW)}

    def refresh(self, agent_id) -> bool:
        """Reads the host; True when what Chat shows changed. A host that does not answer now leaves the last view."""
        host, absent = None, True
        try:
            if self._state_dir(agent_id).is_dir():      # spares an agent that never ran the inspection
                host = self.handle(agent_id)
        except Exception:
            absent = False
        now = self._clock()
        if host is None:
            return self._store(agent_id, {**CLOSED_VIEW, **(self._ended(agent_id) if absent else {})}, now, gone=True)
        status, events = {}, ()
        if host.client is not None:
            try:
                status = host.client.status()
                events = self._read_events(agent_id, host)
            except (HostUnavailable, OSError):
                return False
        return self._store(agent_id, _view(host.record, status), now, events)

    def _ended(self, agent_id) -> dict:
        """``closed_reason`` and ``closed_text`` from the last host's record; empty when it ended as it should."""
        try:
            record = _dict(layout.read_host(self._state_dir(agent_id)))
        except Exception:
            return {}
        state, reason = record.get("state"), _dict(record.get("exit")).get("reason")
        if state in layout.LIVE_STATES or state == "failed" and not isinstance(reason, str):
            reason = "host_gone"        # it died before it could write how it ended
        elif state not in ("closed", "failed"):
            return {}
        if not isinstance(reason, str) or reason in NORMAL_ENDS:
            return {}
        text = END_TEXT.get(reason, "The session ended unexpectedly. Send a message to start it again.")
        return {"closed_reason": reason[:60], "closed_text": text.format(client=table.NAMES[_client_of(record)])}

    def _read_events(self, agent_id, host):
        owner = host.identity["owner"]
        with self._guard:
            known = self._agents[agent_id]
            if known.owner not in (None, owner):
                known.cursor = 0
            known.owner = owner
            since = last = known.cursor
        events = []
        for _ in range(5):
            reply = host.client.events(last)
            page = reply.get("events") if isinstance(reply, dict) else reply
            page = [event for event in page if isinstance(event, dict)] if isinstance(page, list) else []
            events += page
            reply = _dict(reply)
            last = max([last, *(seq for seq in (reply.get("next"), *(event.get("seq") for event in page)) if type(seq) is int)])
            newest = reply.get("seq")
            if not page or not isinstance(newest, int) or newest <= last:
                break
        with self._guard:
            self._agents[agent_id].cursor = last
        self._timing.feed(agent_id, events)
        return [event for event in events if not isinstance(event.get("seq"), int) or event["seq"] > since]

    def _store(self, agent_id, view, now, events=(), *, gone=False):
        with self._guard:
            known = self._agents[agent_id]
            old = known.view
            if gone:
                known.owner, known.cursor = None, 0
            known.events.extend(events)
            if old is None or view["activity"] != old["activity"]:
                if old and now - known.activity_at < ACTIVITY_INTERVAL and _without_activity(view) == _without_activity(old):
                    view = {**view, "activity": old["activity"]}
                else:
                    known.activity_at = now
            known.view, known.read_at = view, now
            feed_account_state(agent_id, view)
            return view["open"] if old is None else _shown(view) != _shown(old)

    def drain_events(self, agent_id) -> list:
        """What ``refresh`` read since the last drain, oldest first."""
        with self._guard:
            events = self._agents[agent_id].events
            drained = [*events]
            events.clear()
            return drained

    # Opening a session

    def _require_managed_mode(self):
        if runtime_mode.switching(self.paths):
            raise ManagedError("runtime_switching", "Agents are being switched. Try again in a minute.", retryable=True)
        if runtime_mode.is_terminal(self.paths):
            raise ManagedError("not_managed", "This agent runs in its terminal")

    def _pause(self, deadline, late):
        if self._clock() >= deadline:
            raise ManagedError(*late, retryable=True)
        self._sleep(POLL_INTERVAL)

    @contextmanager
    def _one_open(self, agent_id, deadline, late):
        with self._guard:
            flight = self._flights.setdefault(agent_id, threading.Lock())
        while not flight.acquire(blocking=False):
            self._pause(deadline, late)
        try:
            yield
        finally:
            flight.release()

    @contextmanager
    def _lifecycle(self, agent_id):
        """Yields whether this caller now holds the agent's lock, which other processes respect too."""
        folder = self._state_dir(agent_id)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(locks.open_lock(folder, "lifecycle.lock", mode=0o600)) as lock:
            try:
                lock.acquire(wait=False)
                held = True
            except BlockingIOError:
                held = False
            try:
                yield held
            finally:
                if held:
                    lock.release()

    @contextmanager
    def hold(self, agent_id, timeout=5.0):
        """Keeps every open of this agent out while the caller changes its launch options."""
        deadline = self._clock() + timeout
        with self._one_open(agent_id, deadline, _OPENING):
            while True:
                with self._lifecycle(agent_id) as held:
                    if held:
                        yield
                        return
                self._pause(deadline, _OPENING)

    def ensure_open(self, profile, timeout=OPEN_TIMEOUT, *, new_conversation=False) -> dict:
        """The agent's ready host, started when none runs; ``timeout`` includes the wait for another caller's open.

        A conversation whose transcript is gone is refused: only ``new_conversation`` starts a fresh one in its place."""
        self._require_managed_mode()
        agent_id = profile["agent_id"]
        deadline = self._clock() + timeout
        with self._one_open(agent_id, deadline, _NOT_READY):
            while True:
                host = self._host(agent_id)
                if host is None:
                    with self._lifecycle(agent_id) as held:
                        # Another process may have started one before the lock was taken.
                        if held and self._host(agent_id) is None:
                            return self._launch(profile, deadline, new_conversation)
                elif host.state == "ready" and host.record.get("session_id"):
                    return self._opened(agent_id, host.record, False, host.record.get("resumed"))
                self._pause(deadline, _NOT_READY)

    @staticmethod
    def _opened(agent_id, record, started, resumed):
        opened = {"agent_id": agent_id, "state": "ready", "started": started,
                  **{name: record.get(name) for name in ("session_id", "transcript_path", "host_pid")}}
        return opened if resumed is None else {**opened, "resumed": bool(resumed)}

    def _launch(self, profile, deadline, new_conversation):
        """Call with the lifecycle lock held and no host running."""
        self._require_managed_mode()
        agent_id, states = profile["agent_id"], None
        if self._client_state is not None:
            states = self._client_state()
        elif self._ready is None:
            from qorqut.native_chat import client_state
            states = client_state.states()
        client = self.client_for(profile, states)
        if not table.available(client):
            raise ManagedError("driver_unavailable", f"Running this agent with {client.capitalize()} is not available yet")
        if states is not None:
            from qorqut.native_chat import client_state
            refused = client_state.refusal(self._label(profile), client, states)
            if refused is not None:
                raise ManagedError(*refused[:2])
        if not self._slots.acquire(blocking=False):
            raise ManagedError("open_busy", "Several sessions are starting right now. Try again in a moment", retryable=True)
        try:
            resume = self._resume_id(agent_id, new_conversation, client)
            record = self._start(profile, resume, max(1.0, deadline - self._clock()), client)
        finally:
            self._slots.release()
        if resume and record.get("session_id") != resume:
            try:
                self.handle(agent_id).client.close("now")
            except Exception:
                pass
            raise ManagedError(*_NOT_RESUMED)
        launch_options.remember(self.paths, agent_id, client)
        return self._opened(agent_id, record, True, bool(resume))

    def _session_row(self, agent_id):
        if self._session_row_source is not None:
            return self._session_row_source(agent_id)
        database = getattr(self._runtime, "database", None)
        if database is None:
            return None
        from qorqut.sessions import store
        with database.read() as uow:
            return store.get(uow.connection, agent_id)

    def _session_entry(self, profile):
        """For an agent that is a session, its model-list entry with the ``effort`` of its row; None for any other."""
        if launch_options.profile_role(profile) != "session":
            return None
        row = self._session_row(profile["agent_id"])
        if row is None:
            raise ManagedError("session_unknown", "This session has no stored record")
        try:
            entry = session_models.entry_for_row(getattr(self.paths, "instance_root", None), row)
        except DomainError as error:
            raise ManagedError(error.code, str(error)) from None
        return {**entry, "effort": row.get("effort") or None}

    def client_for(self, profile, states=None) -> str:
        entry = self._session_entry(profile)
        if entry is not None:
            return entry["client"]
        if states is None:
            ready = self._ready or launch_options.ready_function()
        else:
            def ready(client):
                return (states.get(client) or {}).get("state") == "ready"
        return launch_options.effective_client(self.paths, profile["agent_id"], profile, ready)

    @staticmethod
    def _label(profile) -> str:
        try:
            from qorqut.native_chat import store
            return store.profile_label(profile)
        except Exception:
            return str(_dict(profile).get("name") or "")

    def _resume_id(self, agent_id, new_conversation=False, client=table.CLAUDE):
        """The conversation to resume, or None when a fresh one loses nothing."""
        if new_conversation:
            return None
        if self._resume_override is not None:
            return self._resume_override(agent_id)
        database = getattr(self._runtime, "database", None)
        if database is None:
            return None
        from qorqut.native_chat import selection, store
        with database.read() as uow:
            chosen = selection.selected(uow.connection, agent_id)
            if chosen is None or chosen.provider != table.entry(client)["provider"]:
                return None
            capture = store.get_capture(uow.connection, agent_id, chosen.provider, chosen.conversation_id)
        if not capture:
            return None
        try:
            if capture["transcript_path"] and Path(capture["transcript_path"]).is_file():
                return chosen.conversation_id
        except OSError:
            pass
        if capture.get("receipt_id") or capture.get("captured_length"):
            raise ManagedError("resume_unavailable", "The earlier conversation can't be continued because its file is missing. "
                               "Start a new conversation to carry on without it.")
        return None

    def _prepared(self, agent_id):
        prepare = self._prepare_override
        if prepare is None:
            prepare = getattr(getattr(self._runtime, "managed_launch", None), "prepare_managed", None)
        if prepare is None:
            raise ManagedError("managed_unavailable", "Workspace preparation is not available")
        return prepare(agent_id)

    def _program(self, profile, client, env, command) -> str:
        """The executable to run; ``command`` is a model-list wrapper that ``exec``s into the client."""
        if command:
            if session_models.is_program(command):
                return command
            raise ManagedError("cli_unavailable", "The launch command for this model is not an executable file")
        if self._executable:
            found = shutil.which(self._executable, path=env.get("PATH") or os.environ.get("PATH"))
        else:
            found = agent_cli_launch.locate(table.entry(client)["provider"], env)
        if found:
            return found
        from qorqut.native_chat import client_state
        raise ManagedError("cli_unavailable", client_state.missing_text(self._label(profile), client))

    def _start(self, profile, resume, timeout, client):
        agent_id, entry = profile["agent_id"], self._session_entry(profile)
        command = entry and entry.get("command")
        # Asked before the workspace is prepared, whose own refusal would say nothing the owner can act on.
        self._program(profile, client, {}, command)
        prepared = self._prepared(agent_id)
        workspace = str(prepared["workspace"])
        # None removes a variable in the client, which runs with the owner's HOME and sign-in, not with this service's.
        env = {**agent_cli_launch.owner_variables(), **prepared["env"]}
        homes = {table.CODEX: "CODEX_HOME", table.CLAUDE: "CLAUDE_CONFIG_DIR"}
        if entry and entry.get("home"):
            env[homes[client]] = entry["home"]
        for name in homes.values():     # a conversation is found again only in the folder it was made in
            if name not in env and os.environ.get(name):
                env[name] = os.environ[name]
        found = self._program(profile, client, env, command)
        extra = agent_cli_launch.for_executable(table.entry(client)["provider"], found)
        compaction = getattr(self._runtime, "compaction", None)
        compacts = compaction is not None and compaction.replaces_client(agent_id) is True
        if entry:
            model, effort = entry.get("model"), entry["effort"]
        else:
            chosen = launch_options.read(self.paths, agent_id)
            # A stored model of the other client would keep this one from starting.
            model, effort = table.role_launch_choice(client, launch_options.profile_role(profile),
                                                     chosen.model if models.fits(client, chosen.model) else None, chosen.effort)
        args = [*extra["args"], *table.always_arguments(client), *table.own_compaction_arguments(client, compacts),
                *table.settings_arguments(client, workspace), *table.thinking_arguments(client),
                *table.allowed_tool_arguments(client, workspace), *table.launch_arguments(client, model, effort, workspace)]
        if entry:
            args = session_models.limited_arguments(client, entry, args)
        env["PATH"] = agent_cli_launch.session_path(env) or env.get("PATH") or os.defpath
        spec = {"agent_id": agent_id, "folder": workspace, "executable": found, "args": args,
                "env": {**env, **table.launch_environment(client, own_compaction=compacts), **extra["env"]},
                "resume_session_id": resume, "idle_seconds": self._idle, "client": client, "driver": table.driver(client),
                "permission_mode": table.permission_mode(client, workspace), "model": model, "effort": effort}
        if table.ready_seconds(client) is not None:
            spec["ready_seconds"] = table.ready_seconds(client)
        launcher = self._launcher_for()
        try:
            return self._record(launcher.start_host(self._state_dir(agent_id), spec, timeout=timeout))
        except ManagedError:
            raise
        except Exception as error:      # its detail may hold paths: only the reason is passed on
            reason = str(getattr(error, "reason", "") or "")
        if "resume" in reason:
            raise ManagedError(*_NOT_RESUMED)
        if reason in ("host_unverified", "not_ready"):
            raise ManagedError(*(_NOT_READY if reason == "not_ready" else _UNVERIFIED), retryable=True)
        if reason == "invalid_launch":
            raise ManagedError("host_start_failed", "The session could not be started")
        raise ManagedError("host_failed", "The session could not be started" + (f" ({reason})" if reason else ""),
                           details={"reason": reason} if reason else None)

    # Control

    @staticmethod
    def _ask(host, operation, *arguments):
        if host.client is None:
            raise ManagedError("session_starting", "The session is still starting", retryable=True)
        try:
            return getattr(host.client, operation)(*arguments)
        except (HostUnavailable, OSError) as error:
            raise ManagedError("host_unverified", "The session did not answer", retryable=True) from error

    def _open_host(self, agent_id):
        try:
            host = self.handle(agent_id)
        except HostUnverified:
            raise ManagedError("host_unverified", "The session could not be verified") from None
        if host is None:
            raise ManagedError("session_closed", "This agent has no open session")
        return host

    def interrupt(self, agent_id) -> dict:
        return self._ask(self._open_host(agent_id), "interrupt")

    def answer(self, agent_id, request_id, decision) -> dict:
        return self._ask(self._open_host(agent_id), "answer", request_id, decision)

    def status(self, agent_id) -> dict:
        """The view of this moment, read from the host; ``snapshot`` can be seconds old."""
        host = self._open_host(agent_id)
        return _view(host.record, self._ask(host, "status"))

    def close(self, agent_id, mode="graceful") -> bool:
        """Whether a verified host was asked to close; it then finishes by itself."""
        try:
            host = self.handle(agent_id)
        except HostUnverified:
            return False
        if host is not None:
            self._ask(host, "close", mode)
        return host is not None

    def close_all(self, reason="", mode="graceful") -> list:
        asked = []
        for host in self.running_hosts():
            try:
                if self.close(host["agent_id"], mode):
                    asked.append(host["agent_id"])
            except ManagedError:
                pass
        return asked

    # The first message of a session

    @staticmethod
    def first_message_uuid(agent_id, key, text) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"qorqut-managed-first:{agent_id}:{key}:{_digest(text)}"))

    def send_first(self, agent_id, text, message_uuid, deadline) -> None:
        """Sends straight to the host, because Claude Code announces a session, and so lets it be bound, only once it has a
        message. The input admitted afterwards carries the same uuid (``staged_uuid``), of which the host keeps one copy."""
        with self._guard:
            staged = self._agents[agent_id].staged
            staged[_digest(text)] = message_uuid, self._clock() + STAGED_SECONDS
            while len(staged) > MAX_STAGED:
                del staged[next(iter(staged))]
        while True:
            host = self._host(agent_id)
            if host is None:
                raise ManagedError("session_closed", "This agent's session is not open. Send the message again to start it")
            reply = None
            if host.client is not None:
                try:
                    reply = host.client.send(text, message_uuid, True)
                except (HostUnavailable, OSError):
                    pass        # perhaps delivered: sending the same uuid again is harmless
            if isinstance(reply, dict):
                status, reason = reply.get("status"), reply.get("reason")
                if status == "ok":
                    return
                if reason in ("session_closing", "session_closed"):
                    raise ManagedError("session_closed", "This agent's session is closing. Send the message again to start it")
                if reason == "fenced" or status != "rejected":
                    raise ManagedError("host_rejected", "The session did not take the message")
            self._pause(deadline, _NOT_READY)

    def staged_uuid(self, agent_id, text):
        with self._guard:
            message_uuid, until = self._agents[agent_id].staged.get(_digest(text), (None, 0))
            return message_uuid if until >= self._clock() else None

    def unstage(self, agent_id, text) -> None:
        with self._guard:
            self._agents[agent_id].staged.pop(_digest(text), None)

    def sent_before_exit(self, agent_id, message_uuid):
        """What the ledger of a host that has exited says of a message: "sent", "fenced", "absent" (it never left), or None
        when that cannot be told."""
        try:
            folder = self._state_dir(agent_id)
            if layout.lock_held(folder / layout.LOCK_FILE):
                return None
            ledger = layout.read_private(folder / layout.SENT_FILE, 4 * 1024 * 1024).decode("utf-8", "replace")
        except Exception:
            return None
        found = "absent"
        for line in ledger.splitlines():
            try:
                record = _dict(json.loads(line))
            except ValueError:
                continue
            if record.get("uuid") == message_uuid:
                found = "fenced" if record.get("state") == "fenced" else "sent"
        return found
