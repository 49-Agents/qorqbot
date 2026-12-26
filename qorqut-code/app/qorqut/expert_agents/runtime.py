from __future__ import annotations

from contextlib import contextmanager, suppress
import json
import logging
import os
from pathlib import Path
import re
import signal
import threading
import time
import tomllib
import uuid

from qorqut import agent_cli_launch
from qorqut.managed_runtime import clients as table
from qorqut.managed_runtime import state as layout
from qorqut_operations.contracts import DomainError

from . import prepare as prepare_module
from .common import attempt, instant, invalid, mapping, words
from .prepare import CODEX_CONFIG, CREDENTIAL, LAUNCH_SETTINGS, UNREAD
from .store import is_found

LOG = logging.getLogger(__name__)
OPEN_TIMEOUT = 45.0
POLL_INTERVAL = 0.1
ACTIVITY_CHARACTERS = 160
IDLE_SECONDS = 900
CREDENTIAL_LIMIT = 4096
CONVERSATION = re.compile(r"[A-Za-z0-9_-]{1,128}")
RESUME_WINDOW_SECONDS = 30 * 60
RESUME_TRIES = 5
RESUME_RETRY_SECONDS = 20.0
TAKEOVER_SECONDS = 10.0
TAKEOVER_POLL_SECONDS = 0.1
# How often skills are read again when no signal tells whether they changed, and how long a failed write waits.
SKILLS_REFRESH_SECONDS = 15.0
SKILLS_FOLDERS_PER_TICK = 20
RESUME_TEXT = ('<qorqut-system-input id="expert-resume-after-update" type="resume">\n'
               "Qorqut was updated while you were working, and your turn was cut off. Carry on with what you were doing; "
               "the owner's last message still stands.\n</qorqut-system-input>")


def load_class(classes_root, class_id):
    from . import classes
    return classes.get(Path(classes_root), str(class_id or ""))


def find_executable(program: str, env: dict):
    return attempt(None, lambda: agent_cli_launch.locate(program, env))


def transcript_path(provider: str, conversation_id, folder, env) -> Path | None:
    """The client's own file of one conversation while it is still there: without it nothing can be resumed."""
    identifier = str(conversation_id or "")
    if not CONVERSATION.fullmatch(identifier):
        return None
    if provider == table.CLAUDE:
        from qorqut.managed_runtime.claude_driver import _transcript_path
        path = Path(_transcript_path(str(folder), identifier, env))
        return path if path.is_file() else None
    home = Path(env.get("CODEX_HOME") or Path(env.get("HOME") or os.path.expanduser("~")) / ".codex")
    try:
        return min(home.glob(f"sessions/*/*/*/rollout-*-{identifier}*.jsonl"), default=None)
    except OSError:
        return None


def permission_mode(provider: str, work_folder) -> str:
    try:
        if provider == table.CODEX:
            settings = tomllib.loads((Path(work_folder) / CODEX_CONFIG).read_text(encoding="utf-8"))
            bypass = settings.get("default_permissions") == table.CODEX_FULL_ACCESS
        else:
            settings = json.loads((Path(work_folder) / LAUNCH_SETTINGS).read_text(encoding="utf-8"))
            bypass = settings["permissions"]["defaultMode"] == table.CLAUDE_BYPASS_MODE
    except (OSError, ValueError, KeyError, TypeError):
        bypass = False
    return table.BYPASS if bypass else table.DENY


class ExpertRuntime:
    """Every expert session's client host. ``missing_tools``, ``skills`` (``access.group_skills``), ``skills_signal`` and
    ``startup_context`` are asked with a class; one that fails never keeps a session from starting."""

    RESUME_RETRY_SECONDS = RESUME_RETRY_SECONDS

    def __init__(self, *, operations_root, runtime_root=None, store, classes_root, endpoint, issue_credential, defaults,
                 launcher=None, clock=None, missing_tools=None, startup_context=None, discovery=None, skills=None,
                 skills_signal=None):
        self.operations_root = Path(operations_root)
        self.runtime_root = Path(runtime_root or self.operations_root / ".runtime" / "expert-agents")
        self.store = store
        self.classes_root = Path(classes_root)
        self.endpoint = str(endpoint)
        self.issue_credential = issue_credential
        self.defaults = defaults
        self.missing_tools = missing_tools
        self.startup_context = startup_context
        self.discovery = discovery
        self.skills = skills
        self.skills_signal = skills_signal
        self._launcher_given = launcher
        self._clock = clock or time.monotonic
        self._guard = threading.RLock()
        self._sessions = {}         # session id -> {client, instance, cursor, state_dir, provider, found, activity}
        self._open_locks = {}
        self._tick_lock = threading.Lock()
        self._resumes = {}          # session id -> {key, closed_at, tries} of a carry-on notice still owed
        self._faults = set()
        self._skills_lock = threading.Lock()
        self._skills_written = {}   # work folder's name (its own session's id) -> (signal, time) last written
        self._skills_read = {}      # class id -> (signal, time, skills)
        self._skills_failed = {}    # work folder's name -> time its last write failed

    @property
    def instance_root(self) -> Path:
        return self.operations_root.parent

    def resume_cut_turns(self, now=None) -> list:
        """Tells the sessions whose turn a recent close cut off to carry on and answers their ids. Run it before any
        session opens: the next host begins a new events file."""
        for row in self.store.list():
            try:
                state_dir = self._state_dir(row)
                if self._elsewhere(row) is not None or self._verified(state_dir) is not None:
                    continue
                closed_at = _cut_turn_close(layout.read_events_file(state_dir, 0, 1_000_000))
            except Exception:  # noqa: BLE001
                continue
            if closed_at is not None:
                key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"qorqut-expert-resume:{row['id']}:{closed_at}"))
                self._resumes[row["id"]] = {"key": key, "closed_at": closed_at, "tries": 0}
        return self.retry_resumes(now)

    def owes_resumes(self) -> bool:
        return bool(self._resumes)

    def retry_resumes(self, now=None) -> list:
        """The key stays the same on every try, so a notice that did reach the host is not sent twice."""
        now, told = time.time() if now is None else now, []
        for session_id, owed in list(self._resumes.items()):
            if 0 <= now - owed["closed_at"] <= RESUME_WINDOW_SECONDS and owed["tries"] < RESUME_TRIES:
                owed["tries"] += 1
                try:
                    if self._elsewhere(self.store.get(session_id)) is None:
                        self.send(session_id, RESUME_TEXT, owed["key"])
                        told.append(session_id)
                except Exception as error:  # noqa: BLE001
                    LOG.warning("Expert session %s: the carry-on notice after an update failed (try %d): %s",
                                session_id, owed["tries"], error)
                    continue
            self._resumes.pop(session_id, None)
        return told

    def open(self, session_id) -> dict:
        row = self._row(session_id)
        state_dir = self._state_dir(row)
        with self._guard:
            lock = self._open_locks.setdefault(str(session_id), threading.Lock())
        deadline = self._clock() + OPEN_TIMEOUT
        while not lock.acquire(blocking=False):
            if self._clock() >= deadline:
                raise DomainError("open_busy", "This session is starting; try again in a moment", retryable=True)
            time.sleep(POLL_INTERVAL)
        try:
            # Nothing is prepared for a host that runs: its client read its files at the start, and the startup block
            # takes seconds to make.
            host = self._verified(state_dir)
            start = host is None or getattr(host, "state", "ready") != "ready"
            if start:
                spec = (self._found_spec if is_found(row) else self._own_spec)(session_id, row, state_dir)
                host = self._started(state_dir, spec, deadline)
            self._adopt(session_id, state_dir, host, row)
            if start:
                with suppress(OSError, ValueError):
                    layout.write_json_private(state_dir / "session.json", {
                        "schema_version": 1, "session_id": session_id, "class": str(row.get("class") or ""),
                        "provider": _client_of(row)})
            return self.status(session_id)
        finally:
            lock.release()

    def _own_spec(self, session_id, row, state_dir):
        class_def = load_class(self.classes_root, row.get("class"))
        work_folder = Path(self.store.work_folder(session_id))
        self._prepare(work_folder, class_def, session_id, row.get("class"))
        spec = self._spec(row, work_folder, state_dir)
        _private_folder(state_dir)
        return spec

    def _found_spec(self, session_id, row, state_dir):
        conversation = self._conversation(row)
        if conversation is None:
            raise DomainError("resume_failed", "The conversation of this session is gone")
        held = self._elsewhere(row)
        if held is not None:
            _refuse_busy(held)
            self._take_over(row, held)
        provider, work_folder = str(row.get("client") or ""), Path(row["cwd"])
        env = self._environment(provider, row)
        if transcript_path(provider, conversation.conversation_id, work_folder, env) is None:
            raise DomainError("resume_failed", "The earlier conversation could not be resumed")
        _private_folder(state_dir)
        own = self._own_row_in(work_folder, row.get("class"))
        if own is None:
            settings = self._launch_settings_folder(row, state_dir)
        else:
            settings = work_folder
            self._prepare(work_folder, load_class(self.classes_root, row["class"]), own["id"], row["class"])
        return self._spec(row, work_folder, state_dir, provider=provider, env=env, settings_folder=settings,
                          resume=conversation.conversation_id, conversation=conversation)

    def _conversation(self, row):
        if self.discovery is None:
            return None
        return attempt(None, lambda: self.discovery.conversation(
            row.get("client"), row.get("conversation_id"), row.get("path"), row.get("home"), bool(row.get("default_home"))))

    def _take_over(self, row, held):
        """Ends the idle client that holds the conversation: that exact process, looked up once more, and never by
        SIGKILL."""
        from .found import alive
        process = held.get("pid"), held.get("started")
        again = self._elsewhere(row, fresh=True)
        if again is None or (again.get("pid"), again.get("started")) != process:
            return
        _refuse_busy(again)
        if again.get("multi"):
            raise _held_elsewhere("still_open_elsewhere", again,
                                  "One Codex program is serving this conversation and others. Finish it there and send again.")
        still_open = _held_elsewhere("still_open_elsewhere", held,
                                     "The session is still open in {}. Close it there and send again.")
        if not alive(*process):
            return
        try:
            os.kill(int(process[0]), signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            raise still_open from None
        until = time.monotonic() + TAKEOVER_SECONDS
        while time.monotonic() < until:
            if not alive(*process):
                return
            time.sleep(TAKEOVER_POLL_SECONDS)
        raise still_open

    def _launch_settings_folder(self, row, state_dir):
        files = {LAUNCH_SETTINGS: prepare_module.launch_settings()}
        if row.get("client") == table.CODEX:
            files[CODEX_CONFIG] = prepare_module.codex_config()
        try:
            for name, body in files.items():
                layout.private_directory((state_dir / name).parent)
                layout.write_private(state_dir / name, body)
        except (OSError, ValueError):
            raise DomainError("host_start_failed", "The session's launch settings could not be written") from None
        return state_dir

    def _started(self, state_dir, spec, deadline):
        while True:
            try:
                host = self._launcher().start_host(state_dir, spec, timeout=max(1.0, deadline - self._clock()))
            except Exception as error:  # noqa: BLE001 - its detail may carry paths, so only its reason is told
                raise _launch_failure(error) from None
            if getattr(host, "state", "ready") == "ready":
                return host
            if self._clock() >= deadline:
                raise DomainError("open_timeout", NOT_READY, retryable=True)
            time.sleep(POLL_INTERVAL)

    def _adopt(self, session_id, state_dir, host, row):
        """Keeps and answers the connection to this host instance. Every entry is made here, so a host that ran before this
        process started is ticked and released as one this process opened."""
        instance = getattr(host, "instance", None)
        with self._guard:
            entry = self._sessions.setdefault(session_id, {"cursor": 0})
            if entry.get("client") is None or entry.get("instance") != instance:
                entry.update(client=_host_client(host), cursor=0)
            entry.update(instance=instance, state_dir=Path(state_dir), provider=_client_of(row), found=is_found(row))
            return entry["client"]

    def _prepare(self, work_folder, class_def, session_id, class_id):
        # The bearer on disk stays: a client that still runs is using it.
        stored = attempt("", lambda: layout.read_private(work_folder / CREDENTIAL, CREDENTIAL_LIMIT).decode("utf-8"))
        credential = stored.strip() or self.issue_credential(session_id, str(class_id or ""))
        missing = _asked(self.missing_tools, (), class_def) or ()
        startup = _asked(self.startup_context, "", class_def)
        with self._skills_lock:
            skills = self._read_skills(class_def)
            prepare_module.prepare(work_folder, class_def, endpoint=self.endpoint, session_id=session_id,
                                   instance_root=self.instance_root, credential=credential,
                                   missing=tuple(str(name) for name in missing if str(name).strip()),
                                   startup=startup if isinstance(startup, str) else "", extension_skills=skills)
            self._skills_failed.pop(work_folder.name, None)
            if skills is UNREAD:
                self._skills_written.pop(work_folder.name, None)    # the next tick or message reads them
            else:
                self._skills_read[class_id] = written = getattr(skills, "signal", None), self._clock(), skills
                self._skills_written[work_folder.name] = written[:2]

    def _read_skills(self, class_def):
        if not callable(self.skills):
            return {}
        found = attempt(UNREAD, self.skills, class_def)
        return found if isinstance(found, dict) else UNREAD

    def _signal(self, class_def):
        return _asked(self.skills_signal, None, class_def)

    def _refresh_skills(self, session_id, *, before_prompt=False) -> None:
        """``before_prompt`` does not wait out ``SKILLS_REFRESH_SECONDS``: no message is answered on old files."""
        if not callable(self.skills):
            return
        with self._reported("skills"):
            row = self._row(session_id)
            class_id = row.get("class")
            if not words(class_id):
                return
            work_folder = Path(row["cwd"] if is_found(row) else self.store.work_folder(row["id"]))
            if is_found(row) and self._own_row_in(work_folder, class_id) is None:
                return
            class_def = load_class(self.classes_root, class_id)
            with self._skills_lock:
                current = self._signal(class_def)
                if self._skills_stale(work_folder.name, current, before_prompt):
                    self._write_skills(work_folder, class_id, class_def, current, before_prompt)

    def _refresh_idle_folders(self, ready):
        """The prepared folders no ready host reads: a conversation may be started there from a terminal."""
        if not callable(self.skills):
            return
        rows, left = (), SKILLS_FOLDERS_PER_TICK
        with self._reported("skills"):
            rows = self.store.own_rows()
        classes: dict = {}    # class id -> (class, signal), None for one that cannot be read on this tick
        for row in rows:
            session_id, class_id = row.get("id"), row.get("class")
            if not left:
                break
            if not class_id or session_id in ready or classes.get(class_id, ()) is None:
                continue
            known, classes[class_id] = classes.get(class_id), None
            with self._reported("skills"):
                if known is None:
                    class_def = load_class(self.classes_root, class_id)
                    known = class_def, self._signal(class_def)
                with self._skills_lock:
                    if self._skills_stale(session_id, known[1]):
                        left -= 1
                        work_folder = Path(self.store.work_folder(session_id))
                        if not (work_folder / LAUNCH_SETTINGS).is_file():    # it was never prepared
                            self._skills_written[session_id] = known[1], self._clock()
                        elif not self._write_skills(work_folder, class_id, *known):
                            continue
                classes[class_id] = known

    def _skills_stale(self, name, current, before_prompt=False):
        failed, written = self._skills_failed.get(name), self._skills_written.get(name)
        if failed is None and (written is None or current is not None):
            return written is None or written[0] != current
        since = written[1] if failed is None else failed
        return before_prompt or self._clock() - since >= SKILLS_REFRESH_SECONDS

    def _write_skills(self, work_folder, class_id, class_def, current, before_prompt=False):
        """False when the class's skills cannot be read; a folder that cannot be written is only its own fault."""
        read = self._skills_read.get(class_id)
        if read is None or (read[0] != current if current is not None else
                            before_prompt or self._clock() - read[1] >= SKILLS_REFRESH_SECONDS):
            skills = self._read_skills(class_def)
            read = getattr(skills, "signal", None), self._clock(), skills
            if skills is not UNREAD or current is None:    # without a signal a failed read waits too
                self._skills_read[class_id] = read
        if read[2] is UNREAD:
            return False
        name = work_folder.name
        self._skills_written.pop(name, None)
        with self._reported("skills"):
            try:
                prepare_module.session_skills(work_folder, class_def, read[2])
            except Exception:
                self._skills_failed[name] = self._clock()
                raise
            self._skills_failed.pop(name, None)
            self._skills_written[name] = read[0], self._clock()
        return True

    def _own_row_in(self, work_folder, class_id):
        row = attempt(None, lambda: self.store.get(work_folder.name)) if words(class_id) else None
        return None if row is None or is_found(row) or row.get("class") != class_id else row

    def send(self, session_id, text: str, message_uuid: str) -> dict:
        if not isinstance(text, str) or not text.strip():
            raise invalid("A message needs text")
        self.open(session_id)
        self._refresh_skills(session_id, before_prompt=True)
        with self._guard:
            client = self._sessions.get(session_id, {}).get("client")
        if client is None:
            raise _closed()
        reply = _answered(lambda: client.send(text, message_uuid, True))
        if reply.get("status") == "ok":
            return reply
        reason = reply.get("reason")
        if reason in ("session_starting", "host_busy"):
            raise DomainError("session_opening", "The session is still starting", retryable=True)
        if reason in ("session_closing", "session_closed"):
            raise _closed()
        raise DomainError("host_rejected", "The session did not take the message")

    def interrupt(self, session_id) -> dict:
        host = self._verified(self._state_dir(self._row(session_id)))
        if host is None:
            return {"open": False, "sent": False}
        reply = _answered(lambda: _host_client(host).interrupt())
        return {"open": True, "sent": bool(reply.get("sent"))}

    def apply_options(self, session_id, model=None, effort=None) -> bool:
        """Whether an open host took the values; otherwise they apply at the next start."""
        if model is None and effort is None:
            return False

        def told():
            host = self._verified(self._state_dir(self._row(session_id)))
            return None if host is None else _host_client(host).command("model", model=model, effort=effort)
        reply = mapping(attempt(None, told))
        return reply.get("status") == "ok" and bool(reply.get("accepted"))

    def close(self, session_id) -> dict:
        host = self._verified(self._state_dir(self._row(session_id)))

        def closed():
            _host_client(host).close("graceful")
            return True
        done = host is not None and attempt(False, closed)
        self._forget(session_id)
        return {"closed": done, "open": False}

    def _forget(self, session_id):
        with self._guard:
            self._sessions.pop(session_id, None)

    def status(self, session_id) -> dict:
        """``turn_running`` is None when the host did not answer, so nobody can tell."""
        row = self._row(session_id)
        state_dir = self._state_dir(row)
        host = self._verified(state_dir)
        running = False
        if host is not None:
            reply = attempt(None, lambda: self._adopt(session_id, state_dir, host, row).status())
            running = bool(reply.get("inflight") or reply.get("pending")) if isinstance(reply, dict) else None
        with self._guard:
            activity = self._sessions.get(session_id, {}).get("activity") if running else None
        return {"session_id": session_id, "open": host is not None, "turn_running": running, "activity": activity,
                "client": _client_of(row), "conversation_id": row.get("conversation_id")}

    def tick(self) -> None:
        if self.discovery is not None:
            with self._reported("scan"):
                conversations = self.discovery.scan()
                with self._reported("adopt"):
                    self.store.adopt(conversations)
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            attempt(None, self._take_back_found)    # a store that cannot be read is read again on the next tick
            for session_id in self._open_ids(lambda entry: True):
                attempt(None, self._tick, session_id)
            ready = self._open_ids(lambda entry: entry.get("client") is not None)
            for session_id in ready:
                self._refresh_skills(session_id)
            self._refresh_idle_folders(set(ready))
            for session_id in self._open_ids(lambda entry: entry.get("found")):
                attempt(None, self._release_held, session_id)
        finally:
            self._tick_lock.release()

    def _open_ids(self, wanted):
        with self._guard:
            return [session_id for session_id, entry in self._sessions.items() if wanted(entry)]

    @contextmanager
    def _reported(self, kind):
        """Swallows a failure and logs the first of its kind: this runs every few seconds."""
        try:
            yield
        except Exception as error:  # noqa: BLE001
            if kind not in self._faults:
                self._faults.add(kind)
                LOG.warning("The expert agents' %s failed, and is tried again on the next tick: %s", kind, error)

    def _take_back_found(self):
        """Keeps the connection to each host of a found conversation this process does not know: a host outlives the service
        that started it, and only a known one is ticked and released."""
        if self.discovery is None:
            return
        known = set(self._open_ids(lambda entry: True))

        def take(row):
            state_dir = self._state_dir(row)
            host = self._verified(state_dir)
            if host is not None and getattr(host, "state", "ready") == "ready":
                self._adopt(row["id"], state_dir, host, row)
        for row in self.store.list():
            if row["id"] not in known and is_found(row):
                attempt(None, take, row)

    def _release_held(self, session_id):
        """One conversation never has two writers for longer than a tick. A turn that runs is let finish, and a host that
        does not answer may be in one."""
        if self._elsewhere(self.store.get(session_id)) is not None and self.status(session_id)["turn_running"] is False:
            self.close(session_id)

    def _tick(self, session_id):
        with self._guard:
            entry = self._sessions.get(session_id) or {}    # not a copy: open() may fill in the provider meanwhile
            client, cursor = entry.get("client"), _cursor(entry.get("cursor", 0))
        if client is None:
            return
        try:
            reply = mapping(client.events(since=cursor))
        except Exception:  # noqa: BLE001 - a host that ended is forgotten, any other fault waits for the next tick
            if entry.get("state_dir") is None or self._verified(entry["state_dir"]) is None:
                self._forget(session_id)
            return
        news, ended = {}, False
        for event in reply.get("events") or ():
            if not isinstance(event, dict):
                continue
            kind, text = event.get("type"), event.get("text")
            if kind == "activity" and isinstance(text, str) and text.strip():
                news["activity"] = " ".join(text.split())[:ACTIVITY_CHARACTERS]
            elif kind in ("turn_started", "turn_finished"):
                news["activity"] = None
            if kind == "turn_finished":
                attempt(None, lambda: self.store.sync_session_file(session_id))
                attempt(None, lambda: self.store.mark_reply(session_id, words(event.get("ts")) or layout.now_iso()))
            elif kind == "session_started":
                conversation = event.get("session_id")
                if isinstance(conversation, str) and CONVERSATION.fullmatch(conversation):
                    attempt(None, lambda: self.store.set_conversation(session_id, entry.get("provider") or "", conversation))
            ended = ended or kind == "exited"
        with self._guard:
            current = self._sessions.get(session_id)
            if current is not None and current.get("client") is client:
                current.update(news, cursor=_cursor(reply.get("next", cursor)))
        if ended:
            self._forget(session_id)

    def _spec(self, row, work_folder, state_dir, *, provider=None, env=None, settings_folder=None, resume=None,
              conversation=None) -> dict:
        """The host's launch.json; the options are for a found conversation."""
        provider = str(provider or row.get("provider") or "")
        if provider not in table.CLIENTS:
            raise DomainError("invalid_configuration", "This session's client is not one Qorqbot can run")
        program = table.entry(provider)["provider"]
        env = self._environment(provider) if env is None else env
        settings = Path(work_folder if settings_folder is None else settings_folder)
        executable = find_executable(program, env)
        if not executable:
            raise DomainError("cli_unavailable", table.NAMES[provider] + " is not installed.")
        model, effort = self._chosen_model(provider, row, conversation)
        if provider == table.CODEX:
            model, effort = table.codex_model_effort(model, effort, work_folder)
        extra = agent_cli_launch.for_executable(program, executable)
        arguments = [*(extra.get("args") or ()), *table.always_arguments(provider)]
        if provider == table.CLAUDE:
            arguments += ["--settings", str(settings / LAUNCH_SETTINGS)]
        arguments += [*table.thinking_arguments(provider), *table.launch_arguments(provider, model, effort, settings)]
        if resume is None:
            stored = words(row.get("conversation_id"))
            resume = stored if stored and transcript_path(provider, stored, work_folder, env) is not None else None
        ready = table.ready_seconds(provider)
        return {"agent_id": Path(state_dir).name, "folder": str(work_folder), "executable": executable, "args": arguments,
                "env": {**env, **extra.get("env", {})}, "resume_session_id": resume, "idle_seconds": IDLE_SECONDS,
                "client": provider, "driver": table.driver(provider), "permission_mode": permission_mode(provider, settings),
                "model": model, "effort": effort, **({} if ready is None else {"ready_seconds": ready})}

    def _chosen_model(self, provider, row, conversation):
        found = self.defaults(provider) if callable(self.defaults) else None
        model, effort = found if isinstance(found, (tuple, list)) and len(found) == 2 else (None, None)
        used = None if conversation is None else words(conversation.model)
        return words(row.get("model")) or used or words(model), words(row.get("effort")) or words(effort)

    def option_defaults(self, row) -> tuple:
        conversation = self._conversation(row) if is_found(row) else None
        return self._chosen_model(_client_of(row), {}, conversation)

    def _environment(self, provider, row=None) -> dict:
        env = agent_cli_launch.session_environment({})
        for name, value in agent_cli_launch.owner_variables().items():
            env.setdefault(name, value)
        for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            if not env.get(name) and os.environ.get(name):
                env[name] = os.environ[name]
        if is_found(row):
            home = "CLAUDE_CONFIG_DIR" if provider == table.CLAUDE else "CODEX_HOME"
            if row["default_home"]:
                env[home] = None    # the driver takes it out of the client's environment; left out here it is inherited
            elif words(row["home"]):
                env[home] = row["home"]
        env["PATH"] = agent_cli_launch.session_path(env) or env.get("PATH") or os.defpath
        env.update(table.launch_environment(provider, own_compaction=False))
        return env

    def elsewhere(self, session_id) -> dict | None:
        """``{app, busy}`` of the client outside Qorqbot that holds this session's conversation now, or None."""
        held = attempt(None, lambda: self._elsewhere(self.store.get(session_id)))
        return None if held is None else {"app": held.get("app"), "busy": bool(held.get("busy"))}

    def _elsewhere(self, row, *, fresh=False) -> dict | None:
        if self.discovery is None or not is_found(row):
            return None
        held = attempt(None, lambda: self.discovery.elsewhere(row, fresh=fresh))
        return held if isinstance(held, dict) else None

    def _row(self, session_id):
        row = self.store.get(session_id)
        if not isinstance(row, dict):
            raise DomainError("not_found", "This session does not exist")
        if row.get("archived"):
            raise DomainError("not_found", "This session is archived")
        return row

    def _state_dir(self, row):
        identifier = str(row.get("uuid") or "")
        if attempt(None, lambda: str(uuid.UUID(identifier))) != identifier:
            raise DomainError("invalid_configuration", "This session has no usable runtime identity")
        return Path(self.runtime_root) / identifier

    def _launcher(self):
        if self._launcher_given is not None:
            return self._launcher_given
        from qorqut.managed_runtime import launcher
        return launcher

    def _verified(self, state_dir):
        found = attempt(None, lambda: self._launcher().inspect_host(state_dir))
        return getattr(found, "host", None) if getattr(found, "status", None) == "running" else None


NOT_READY = "The session did not become ready in time"
OTHER_CLIENT = {"claude-app": "the Claude app", "terminal": "a terminal"}


def _asked(question, default, class_def):
    return attempt(default, question, class_def) if callable(question) else default


def _client_of(row):
    return str(row.get("provider") or row.get("client") or "")


def _private_folder(path):
    try:
        layout.private_directory(path)
    except (OSError, ValueError):
        raise DomainError("host_start_failed", "The session could not be started") from None


def _refuse_busy(held):
    if held.get("busy"):
        raise _held_elsewhere("busy_elsewhere", held, "This session is answering in {}.")


def _held_elsewhere(code, held, message):
    app = str(held.get("app") or "")
    return DomainError(code, message.format(OTHER_CLIENT.get(app, "another app")), retryable=True, details={"app": app})


def _host_client(host):
    found = getattr(host, "client", None)
    return found() if callable(found) else found


def _cursor(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _closed():
    return DomainError("session_closed", "This session is not open")


def _launch_failure(error):
    reason = str(getattr(error, "reason", "") or "")
    if "resume" in reason:
        return DomainError("resume_failed", "The earlier conversation could not be resumed")
    if reason == "host_unverified":
        return DomainError(reason, "The session could not be verified", retryable=True)
    if reason == "not_ready":
        return DomainError("open_timeout", NOT_READY, retryable=True)
    if reason == "invalid_launch":
        return DomainError("host_start_failed", "The session could not be started")
    return DomainError("host_failed", "The session could not be started" + (f" ({reason})" if reason else ""))


def _answered(call):
    """The host's answer, {} for one that is no object; a lost host becomes an error the routes can translate."""
    from qorqut.managed_runtime.client import HostUnavailable
    try:
        return mapping(call())
    except Exception as error:  # noqa: BLE001
        reason = error.reason if isinstance(error, HostUnavailable) else None
    if reason in ("no_host", "not_running"):
        raise _closed()
    if reason == "instance_changed":
        raise DomainError("session_opening", "The session was restarted; try again in a moment", retryable=True)
    raise DomainError("host_unverified", "The session did not answer", retryable=True)


def _cut_turn_close(events) -> float | None:
    """When (epoch seconds) the host was asked to close while a turn was running, else None."""
    running = False
    for event in events:
        kind = event.get("type")
        if kind in ("turn_started", "turn_finished"):
            running = kind == "turn_started"
        elif kind == "host_state" and event.get("state") == "closing":
            moment = instant(event.get("ts")) if running else None
            return None if moment is None else moment.timestamp()
    return None
