"""One expert session's client: prepare its work folder, open, send, interrupt, close, and keep the store in step.

An expert session is not a registered agent. It reuses only the layer below one: the detached host, its control socket and the
two drivers (``managed_runtime/launcher.py``, ``host.py``, ``claude_driver.py``, ``codex_driver.py``, ``client.py``), which take
a folder, an executable, arguments and an environment and know nothing of profiles. The host's state folder is the session
row's internal ``uuid`` under the installation's expert runtime folder, because the launcher names a host's state folder by the
identity it is given; the session id the owner sees stays the store's own.

``open`` prepares the work folder on every call (so a changed class reaches the next open) and then either uses the verified
host that is already running or starts one: a stored conversation is resumed only when its transcript file is still there,
otherwise the session starts fresh. ``tick`` is called by a service thread every few seconds: it reads the host events of every
open session and, on ``turn_finished``, copies ``SESSION.md`` and the reply mark into the store, so the screen and the unread
dot follow a turn that ended while nothing else was looking.

Everything that belongs to another module is injected (the store, the class loader's root, the credential issuer, Ordubashy's
defaults) or imported lazily inside a function, so this module and its tests run against fakes.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import tomllib
import uuid
from datetime import datetime
from pathlib import Path

from qorqut import agent_cli_launch
from qorqut.managed_runtime import clients as table
from qorqut.managed_runtime import state as layout
from qorqut_operations.contracts import DomainError

from . import prepare as prepare_module

OPEN_TIMEOUT = 45.0
ACTIVITY_CHARACTERS = 160      # the status line shows one clipped line
POLL_INTERVAL = 0.1
IDLE_SECONDS = 900
SESSION_FILE = "session.json"
CREDENTIAL_LIMIT = 4096
SESSION_FILE_VERSION = 1
CLIENT_HOMES = ("CLAUDE_CONFIG_DIR", "CODEX_HOME")
LOG = logging.getLogger(__name__)
CONVERSATION = re.compile(r"[A-Za-z0-9_-]{1,128}")
# A deploy closes every open session, and one closed in the middle of a turn waits, silent, for the owner's next message.
# When the service starts again it tells such a session to carry on, once, if the close was recent.
RESUME_WINDOW_SECONDS = 30 * 60
RESUME_TRIES = 5
RESUME_RETRY_SECONDS = 20.0
RESUME_TEXT = ('<qorqut-system-input id="expert-resume-after-update" type="resume">\n'
               "Qorqut was updated while you were working, and your turn was cut off. Carry on with what you were doing; "
               "the owner's last message still stands.\n</qorqut-system-input>")


# -- what belongs to another module ------------------------------------------------------------------------------------

def load_class(classes_root, class_id):
    """One class from a class folder you install, as the installation loaded it (``classes.py``, imported where it is needed)."""
    from qorqut.expert_agents import classes
    return classes.get(Path(classes_root), str(class_id or ""))


def find_executable(program: str, env: dict):
    """The client CLI to run for ``program`` (``claude`` or ``codex``), or None (``agent_cli_launch`` is the one place)."""
    try:
        return agent_cli_launch.locate(program, env)
    except Exception:  # noqa: BLE001 - not finding one is "not installed"
        return None


def transcript_path(provider: str, conversation_id, folder, env) -> Path | None:
    """The client's own transcript file of one conversation, when it is still there.

    Claude Code files a session under its configuration folder; Codex writes a rollout file under its own home. A missing file
    means the conversation cannot be resumed, and the session starts fresh instead."""
    identifier = str(conversation_id or "")
    if not CONVERSATION.fullmatch(identifier):
        return None
    if provider == table.CLAUDE:
        from qorqut.managed_runtime.claude_driver import _transcript_path
        path = Path(_transcript_path(str(folder), identifier, env))
        return path if path.is_file() else None
    home = env.get("CODEX_HOME") or str(Path(env.get("HOME") or os.path.expanduser("~")) / ".codex")
    pattern = "sessions/*/*/*/rollout-*-%s*.jsonl" % identifier
    try:
        return next(iter(sorted(Path(home).glob(pattern))), None)
    except OSError:
        return None


def permission_mode(provider: str, work_folder) -> str:
    """How the host answers the client's permission requests for this session: ``bypass`` when the work folder's prepared
    settings say so, ``deny`` for anything else (a missing file is never permission)."""
    folder = Path(work_folder)
    try:
        if provider == table.CODEX:
            settings = tomllib.loads((folder / prepare_module.CODEX_CONFIG).read_text(encoding="utf-8"))
            return table.BYPASS if settings.get("default_permissions") == table.CODEX_FULL_ACCESS else table.DENY
        settings = json.loads((folder / prepare_module.LAUNCH_SETTINGS).read_text(encoding="utf-8"))
        mode = settings["permissions"]["defaultMode"]
    except (OSError, ValueError, KeyError, TypeError):
        return table.DENY
    return table.BYPASS if mode == table.CLAUDE_BYPASS_MODE else table.DENY


class ExpertRuntime:
    """The service's side of every expert session's client.

    ``missing_tools`` (optional) is asked for the class's tools this installation does not have, so the session is told which
    ones those are; a class whose tools are all there, or no callable at all, leaves the note out. ``startup_context``
    (optional) is asked for the block a session opens with — the coordinator's copied sections and the live snapshot — so the
    session has its evidence before its first message; a block that cannot be made leaves the session opening without one.
    """

    def __init__(self, *, operations_root, runtime_root=None, store, classes_root, endpoint, issue_credential, defaults,
                 launcher=None, clock=None, missing_tools=None, startup_context=None):
        self.operations_root = Path(operations_root)
        self.runtime_root = (Path(runtime_root) if runtime_root is not None
                             else self.operations_root / ".runtime" / "expert-agents")
        self.store = store
        self.classes_root = Path(classes_root)
        self.endpoint = str(endpoint)
        self.issue_credential = issue_credential
        self.defaults = defaults
        self.missing_tools = missing_tools
        self.startup_context = startup_context
        self._launcher_given = launcher
        self._clock = clock or time.monotonic
        self._guard = threading.RLock()
        self._sessions: dict = {}
        self._open_locks: dict = {}
        self._tick_lock = threading.Lock()
        self._resumes: dict = {}

    @property
    def instance_root(self) -> Path:
        """The installation root: the operations folder this runtime was given is the instance's own ``operations/``."""
        return self.operations_root.parent

    # -- after an update -----------------------------------------------------------------------------------------------

    def resume_cut_turns(self, now=None) -> list:
        """Find every session whose turn a close cut off, recently, and tell it to carry on; answer the ids told.

        Run once when the service starts, before any session is opened: a closed host's ``events.jsonl`` still says
        whether a turn was running when it was asked to close, and the next host starts a fresh file, so what is found
        is kept in ``_resumes``. A session that cannot be told yet (its start can outlast the open timeout while the
        service itself is starting) is tried again by ``retry_resumes``. Archived sessions, running hosts and closes
        older than ``RESUME_WINDOW_SECONDS`` are left alone."""
        for row in self.store.list():
            try:
                state_dir = self._state_dir(row)
                if self._verified(state_dir) is not None:
                    continue
                closed_at = _cut_turn_close(layout.read_events_file(state_dir, 0, 1_000_000))
            except Exception:  # noqa: BLE001 - one session that cannot be read never stops the rest
                continue
            if closed_at is not None:
                key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"qorqut-expert-resume:{row['id']}:{closed_at}"))
                self._resumes[row["id"]] = {"key": key, "closed_at": closed_at, "tries": 0}
        return self.retry_resumes(now)

    RESUME_RETRY_SECONDS = RESUME_RETRY_SECONDS

    def owes_resumes(self) -> bool:
        return bool(self._resumes)

    def retry_resumes(self, now=None) -> list:
        """Send the carry-on notice to each session still owed one; answer the ids told. The same key every try, so a
        notice that did reach the host is not sent twice."""
        now = time.time() if now is None else now
        told = []
        for session_id, owed in list(self._resumes.items()):
            if not 0 <= now - owed["closed_at"] <= RESUME_WINDOW_SECONDS or owed["tries"] >= RESUME_TRIES:
                self._resumes.pop(session_id, None)
                continue
            owed["tries"] += 1
            try:
                self.send(session_id, RESUME_TEXT, owed["key"])
            except Exception as error:  # noqa: BLE001 - tried again on a later tick
                LOG.warning("Expert session %s: the carry-on notice after an update failed (try %d): %s",
                            session_id, owed["tries"], error)
                continue
            self._resumes.pop(session_id, None)
            told.append(session_id)
        return told

    # -- opening ------------------------------------------------------------------------------------------------------

    def open(self, session_id) -> dict:
        """Prepare the work folder, use the verified host that is running or start one, and answer the session's status.

        One open per session at a time: a second caller waits for the first and then uses its host, so a session is never
        prepared or started twice. The row's stored conversation is resumed when its transcript file is still there."""
        row = self._row(session_id)
        state_dir = self._state_dir(row)
        lock = self._open_lock(session_id)
        deadline = self._clock() + OPEN_TIMEOUT
        while not lock.acquire(blocking=False):
            if self._clock() >= deadline:
                raise DomainError("open_busy", "This session is starting; try again in a moment", retryable=True)
            time.sleep(POLL_INTERVAL)
        try:
            return self._open(session_id, row, state_dir, deadline)
        finally:
            lock.release()

    def _open(self, session_id, row, state_dir, deadline):
        # A host that already runs needs nothing prepared: its client read its instructions when it started, and rebuilding
        # the startup block (the coordinator's context and the live snapshot) before every message would hold each one back
        # by seconds. The work folder is prepared only for a host that is started here.
        running = self._verified(state_dir)
        if running is not None and getattr(running, "state", "ready") == "ready":
            self._adopt(session_id, state_dir, running, row)
            return self.status(session_id)
        class_def = load_class(self.classes_root, row.get("class"))
        work_folder = Path(self.store.work_folder(session_id))
        credential = self._credential(work_folder) or self.issue_credential(session_id, str(row.get("class") or ""))
        prepare_module.prepare(work_folder, class_def, endpoint=self.endpoint, session_id=session_id,
                               instance_root=self.instance_root, credential=credential, missing=self._missing(class_def),
                               startup=self._startup(class_def))
        spec = self._spec(row, work_folder, state_dir)
        try:
            layout.private_directory(state_dir)
        except (OSError, ValueError):
            raise DomainError("host_start_failed", "The session could not be started") from None
        host = self._started(state_dir, spec, deadline)
        self._adopt(session_id, state_dir, host, row)
        self._write_session_file(state_dir, session_id, row)
        return self.status(session_id)

    def _credential(self, work_folder) -> str | None:
        """The bearer of this session already on disk, or None: an open that finds a running host must not revoke the
        credential that client is using."""
        try:
            found = layout.read_private(Path(work_folder) / prepare_module.CREDENTIAL, CREDENTIAL_LIMIT).decode("utf-8")
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        return found.strip() or None

    def _started(self, state_dir, spec, deadline):
        """The verified host of this session, started when none runs. A host that is still starting or closing is waited for."""
        while True:
            remaining = max(1.0, deadline - self._clock())
            try:
                host = self._launcher().start_host(state_dir, spec, timeout=remaining)
            except Exception as error:  # noqa: BLE001 - LaunchError and anything the launcher raised; its detail may carry paths
                raise _launch_failure(error) from None
            if getattr(host, "state", "ready") == "ready":
                return host
            if self._clock() >= deadline:
                raise DomainError("open_timeout", "The session did not become ready in time", retryable=True)
            time.sleep(POLL_INTERVAL)

    def _adopt(self, session_id, state_dir, host, row):
        """Keep the connection to exactly this host instance; a new instance restarts the event cursor at its own first event."""
        instance = getattr(host, "instance", None)
        with self._guard:
            entry = self._sessions.setdefault(session_id, {"cursor": 0})
            if entry.get("instance") != instance or entry.get("client") is None:
                entry["client"] = _host_client(host)
                entry["cursor"] = 0
            entry.update(instance=instance, state_dir=Path(state_dir), provider=str(row.get("provider") or ""))

    def _write_session_file(self, state_dir, session_id, row) -> None:
        """The one thing in the host's state folder that names the session the owner sees (the folder itself is its uuid)."""
        try:
            layout.write_json_private(Path(state_dir) / SESSION_FILE, {
                "schema_version": SESSION_FILE_VERSION, "session_id": session_id,
                "class": str(row.get("class") or ""), "provider": str(row.get("provider") or "")})
        except (OSError, ValueError):
            pass

    # -- control ------------------------------------------------------------------------------------------------------

    def send(self, session_id, text: str, message_uuid: str) -> dict:
        """Open the session when needed, then hand one owner message to its client."""
        if not isinstance(text, str) or not text.strip():
            raise DomainError("validation_error", "A message needs text")
        self.open(session_id)
        client = self._client(session_id)
        try:
            reply = client.send(text, message_uuid, True)
        except Exception as error:  # noqa: BLE001 - the host went away between the open and the message
            raise _host_failure(error) from None
        if not isinstance(reply, dict) or reply.get("status") != "ok":
            raise _refused(reply)
        return reply

    def interrupt(self, session_id) -> dict:
        """Stop the running turn. A session with no open host ignores it."""
        row = self._row(session_id)
        host = self._verified(self._state_dir(row))
        if host is None:
            return {"open": False, "sent": False}
        try:
            reply = _host_client(host).interrupt()
        except Exception as error:  # noqa: BLE001
            raise _host_failure(error) from None
        return {"open": True, "sent": bool(isinstance(reply, dict) and reply.get("sent"))}

    def apply_options(self, session_id, model=None, effort=None) -> bool:
        """Hand a newly set model and/or effort to the session's open host (the host's ``model`` command), so it applies
        from the next message. False when no host is open, nothing was set, or the host did not take it: the stored value
        then applies at the next start. Nothing here starts a host."""
        if model is None and effort is None:
            return False
        try:
            host = self._verified(self._state_dir(self._row(session_id)))
            if host is None:
                return False
            reply = _host_client(host).command("model", model=model, effort=effort)
        except Exception:  # noqa: BLE001 - the stored value still applies at the next start
            return False
        return isinstance(reply, dict) and reply.get("status") == "ok" and bool(reply.get("accepted"))

    def close(self, session_id) -> dict:
        """Ask the session's host to close and forget it here. The work folder and the index row are untouched."""
        row = self._row(session_id)
        host = self._verified(self._state_dir(row))
        closed = False
        if host is not None:
            try:
                _host_client(host).close("graceful")
                closed = True
            except Exception:  # noqa: BLE001 - a host that went away is closed already
                closed = False
        with self._guard:
            self._sessions.pop(session_id, None)
        return {"closed": closed, "open": False}

    # -- reading ------------------------------------------------------------------------------------------------------

    def status(self, session_id) -> dict:
        """``{open, turn_running, client, conversation_id}`` for the screen and the routes."""
        row = self._row(session_id)
        state_dir = self._state_dir(row)
        host = self._verified(state_dir)
        turn_running = False
        if host is not None:
            try:
                reply = self._client(session_id, state_dir, host).status()
            except Exception:  # noqa: BLE001 - an unanswered status is "no turn running"
                reply = None
            if isinstance(reply, dict):
                turn_running = bool(reply.get("inflight")) or bool(reply.get("pending"))
        with self._guard:
            activity = (self._sessions.get(session_id) or {}).get("activity") if turn_running else None
        return {"session_id": session_id, "open": host is not None, "turn_running": turn_running, "activity": activity,
                "client": str(row.get("provider") or ""), "conversation_id": row.get("conversation_id")}

    def events_since(self, session_id, cursor=0) -> tuple:
        """The host events after ``cursor`` and the cursor to ask from next (both unchanged while no host runs)."""
        start = _cursor(cursor)
        row = self._row(session_id)
        state_dir = self._state_dir(row)
        host = self._verified(state_dir)
        if host is None:
            return [], start
        try:
            reply = self._client(session_id, state_dir, host).events(since=start)
        except Exception as error:  # noqa: BLE001
            raise _host_failure(error) from None
        if not isinstance(reply, dict):
            return [], start
        events = [event for event in reply.get("events") or () if isinstance(event, dict)]
        return events, _cursor(reply.get("next", start))

    # -- the service thread -------------------------------------------------------------------------------------------

    def tick(self) -> None:
        """Read the new host events of every open session and keep the store in step. One session's fault never stops the rest."""
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            with self._guard:
                session_ids = list(self._sessions)
            for session_id in session_ids:
                try:
                    self._tick(session_id)
                except Exception:  # noqa: BLE001 - a session that cannot be read is read again on the next tick
                    continue
        finally:
            self._tick_lock.release()

    def _tick(self, session_id) -> None:
        with self._guard:
            entry = self._sessions.get(session_id)
            if entry is None or entry.get("client") is None:
                return
            client, cursor = entry["client"], _cursor(entry.get("cursor", 0))
        try:
            reply = client.events(since=cursor)
        except Exception:  # noqa: BLE001 - a host that ended is forgotten, any other fault waits for the next tick
            self._forget_if_gone(session_id)
            return
        if not isinstance(reply, dict):
            return
        ended, activity = False, ...       # ... = no activity news in this batch
        for event in reply.get("events") or ():
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            # The last thing the client said it is doing ("Thinking", "Using context_find", a line of its reply): the
            # chat's status line above the box. A turn that starts or ends clears it.
            if kind == "activity" and isinstance(event.get("text"), str) and event["text"].strip():
                activity = " ".join(event["text"].split())[:ACTIVITY_CHARACTERS]
            elif kind in ("turn_started", "turn_finished"):
                activity = None
            if kind == "session_started":
                self._remember_conversation(session_id, entry.get("provider"), event)
            elif kind == "turn_finished":
                self._turn_finished(session_id, event)
            elif kind == "exited":
                ended = True
        with self._guard:
            current = self._sessions.get(session_id)
            if current is not None and current.get("client") is client:
                current["cursor"] = _cursor(reply.get("next", cursor))
                if activity is not ...:
                    current["activity"] = activity
        if ended:
            with self._guard:
                self._sessions.pop(session_id, None)

    def _remember_conversation(self, session_id, provider, event) -> None:
        conversation = event.get("session_id")
        if not isinstance(conversation, str) or not CONVERSATION.fullmatch(conversation):
            return
        try:
            self.store.set_conversation(session_id, str(provider or ""), conversation)
        except Exception:  # noqa: BLE001 - the next event or open stores it again
            pass

    def _turn_finished(self, session_id, event) -> None:
        try:
            self.store.sync_session_file(session_id)
        except Exception:  # noqa: BLE001 - a missing or unreadable SESSION.md changes nothing
            pass
        at = event.get("ts")
        try:
            self.store.mark_reply(session_id, at if isinstance(at, str) and at else layout.now_iso())
        except Exception:  # noqa: BLE001
            pass

    def _forget_if_gone(self, session_id) -> None:
        with self._guard:
            entry = self._sessions.get(session_id)
            state_dir = entry.get("state_dir") if entry is not None else None
        if state_dir is None or self._verified(state_dir) is None:
            with self._guard:
                self._sessions.pop(session_id, None)

    # -- the launch specification -------------------------------------------------------------------------------------

    def _spec(self, row, work_folder, state_dir) -> dict:
        """The launch.json contents of this session's host: the client fixed at creation, its folder, arguments and
        environment, the conversation to resume and how the host answers permission requests."""
        provider = str(row.get("provider") or "")
        if provider not in table.CLIENTS:
            raise DomainError("invalid_configuration", "This session's client is not one Qorqbot can run")
        program = table.entry(provider)["provider"]
        env = self._environment(provider)
        executable = find_executable(program, env)
        if not executable:
            raise DomainError("cli_unavailable", table.NAMES[provider] + " is not installed.")
        model, effort = self._launch_model(provider, row, work_folder)
        extra = agent_cli_launch.for_executable(program, executable)
        arguments = list(extra.get("args") or ())
        arguments += table.always_arguments(provider)
        if provider == table.CLAUDE:
            arguments += ["--settings", str(Path(work_folder) / prepare_module.LAUNCH_SETTINGS)]
        arguments += table.thinking_arguments(provider)
        arguments += table.launch_arguments(provider, model, effort, work_folder)
        spec = {"agent_id": Path(state_dir).name, "folder": str(work_folder), "executable": executable, "args": arguments,
                "env": {**env, **extra.get("env", {})}, "resume_session_id": self._resume_id(row, work_folder, provider, env),
                "idle_seconds": IDLE_SECONDS, "client": provider, "driver": table.driver(provider),
                "permission_mode": permission_mode(provider, work_folder), "model": model, "effort": effort}
        ready = table.ready_seconds(provider)
        if ready is not None:
            spec["ready_seconds"] = ready
        return spec

    def _launch_model(self, provider, row, work_folder):
        """The model and effort the client starts with: the session's own, else Ordubashy's role default."""
        model, effort = row.get("model"), row.get("effort")
        default_model, default_effort = self._defaults(provider)
        model = model if isinstance(model, str) and model else default_model
        effort = effort if isinstance(effort, str) and effort else default_effort
        if provider == table.CODEX:
            model, effort = table.codex_model_effort(model, effort, work_folder)
        return model, effort

    def role_defaults(self, provider) -> tuple:
        """``(model, effort)`` Ordubashy's role starts a session of ``provider`` with when the row names neither: what the
        options route shows as the session's defaults."""
        return self._defaults(provider)

    def _defaults(self, provider):
        if not callable(self.defaults):
            return None, None
        found = self.defaults(provider)
        model, effort = found if isinstance(found, (tuple, list)) and len(found) == 2 else (None, None)
        return (model if isinstance(model, str) and model else None,
                effort if isinstance(effort, str) and effort else None)

    def _missing(self, class_def) -> tuple:
        """The class's tools this installation does not have. A catalog that cannot be asked names nothing: the session
        still starts, it is only not told about the tools."""
        if not callable(self.missing_tools):
            return ()
        try:
            found = self.missing_tools(class_def)
        except Exception:  # noqa: BLE001 - the note is guidance, never a reason not to start
            return ()
        return tuple(str(name) for name in found or () if str(name).strip())

    def _startup(self, class_def) -> str:
        """The block the session opens with. A block that cannot be made is left out: the session still starts, it only
        opens without the evidence the block would have carried."""
        if not callable(self.startup_context):
            return ""
        try:
            found = self.startup_context(class_def)
        except Exception:  # noqa: BLE001 - the block is guidance, never a reason not to start
            return ""
        return found if isinstance(found, str) else ""

    def _resume_id(self, row, work_folder, provider, env):
        """The conversation to resume, or None for a fresh start: the row's own while its transcript file is still there."""
        conversation = row.get("conversation_id")
        if not isinstance(conversation, str) or not conversation:
            return None
        return conversation if transcript_path(provider, conversation, work_folder, env) is not None else None

    def _environment(self, provider) -> dict:
        """The client's environment: the owner's own variables, the installation's client home, the search PATH a session
        gets and the client's permanent settings. No owner Settings>environment pair is passed."""
        env = agent_cli_launch.session_environment({})
        for name, value in agent_cli_launch.owner_variables().items():
            env.setdefault(name, value)
        for name in CLIENT_HOMES:
            if not env.get(name) and os.environ.get(name):
                env[name] = os.environ[name]
        env["PATH"] = agent_cli_launch.session_path(env) or env.get("PATH") or os.defpath
        # The client's own compaction stays on: Qorqbot does not compact an expert session's conversation.
        env.update(table.launch_environment(provider, own_compaction=False))
        return env

    # -- the store's rows and this session's host folder ---------------------------------------------------------------

    def _row(self, session_id):
        row = self.store.get(session_id)
        if not isinstance(row, dict):
            raise DomainError("not_found", "This session does not exist")
        if row.get("archived"):
            raise DomainError("not_found", "This session is archived")
        return row

    def _state_dir(self, row) -> Path:
        identifier = str(row.get("uuid") or "")
        try:
            if not identifier or str(uuid.UUID(identifier)) != identifier:
                raise ValueError("uuid")
        except (ValueError, AttributeError, TypeError):
            raise DomainError("invalid_configuration", "This session has no usable runtime identity") from None
        return Path(self.runtime_root) / identifier

    def _open_lock(self, session_id):
        with self._guard:
            return self._open_locks.setdefault(str(session_id), threading.Lock())

    # -- the host -----------------------------------------------------------------------------------------------------

    def _launcher(self):
        if self._launcher_given is not None:
            return self._launcher_given
        from qorqut.managed_runtime import launcher as module
        return module

    def _inspection(self, state_dir):
        try:
            return self._launcher().inspect_host(state_dir)
        except Exception:  # noqa: BLE001 - a host that cannot be inspected is not running
            return None

    def _verified(self, state_dir):
        """The verified host of this session, or None."""
        inspection = self._inspection(state_dir)
        if inspection is None or getattr(inspection, "status", None) != "running":
            return None
        return getattr(inspection, "host", None)

    def _client(self, session_id, state_dir=None, host=None):
        """The connection to this session's verified host, pinned to exactly that instance."""
        with self._guard:
            entry = self._sessions.get(session_id)
            client = entry.get("client") if entry is not None else None
            instance = entry.get("instance") if entry is not None else None
        if client is not None and (host is None or instance == getattr(host, "instance", None)):
            return client
        if host is None:
            raise DomainError("session_closed", "This session is not open")
        client = _host_client(host)
        with self._guard:
            entry = self._sessions.setdefault(session_id, {"cursor": 0})
            if entry.get("instance") != getattr(host, "instance", None):
                entry["cursor"] = 0
            entry.update(client=client, instance=getattr(host, "instance", None),
                         state_dir=Path(state_dir) if state_dir is not None else entry.get("state_dir"))
        return client


# -- small helpers ----------------------------------------------------------------------------------------------------

def _host_client(host):
    """The ``HostClient`` of a verified host (``VerifiedHost.client()``; a fake host may hold one already)."""
    found = getattr(host, "client", None)
    return found() if callable(found) else found


def _cursor(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _launch_failure(error):
    """A launcher failure as a domain error in the owner's plain words; the launcher's own detail may carry paths."""
    reason = str(getattr(error, "reason", "") or "")
    if "resume" in reason:
        return DomainError("resume_failed", "The earlier conversation could not be resumed")
    if reason == "host_unverified":
        return DomainError("host_unverified", "The session could not be verified", retryable=True)
    if reason == "not_ready":
        return DomainError("open_timeout", "The session did not become ready in time", retryable=True)
    if reason == "invalid_launch":
        return DomainError("host_start_failed", "The session could not be started")
    return DomainError("host_failed", "The session could not be started" + (" (%s)" % reason if reason else ""))


def _host_failure(error):
    """A lost host as a domain error the routes can translate."""
    from qorqut.managed_runtime.client import HostUnavailable
    if isinstance(error, HostUnavailable):
        if error.reason in ("no_host", "not_running"):
            return DomainError("session_closed", "This session is not open")
        if error.reason == "instance_changed":
            return DomainError("session_opening", "The session was restarted; try again in a moment", retryable=True)
    return DomainError("host_unverified", "The session did not answer", retryable=True)


def _refused(reply):
    """A host that did not take the message, in the codes the routes already know."""
    reason = str(reply.get("reason") or "") if isinstance(reply, dict) else ""
    if reason in ("session_starting", "host_busy"):
        return DomainError("session_opening", "The session is still starting", retryable=True)
    if reason in ("session_closing", "session_closed"):
        return DomainError("session_closed", "This session is not open")
    return DomainError("host_rejected", "The session did not take the message")


def _cut_turn_close(events) -> float | None:
    """The time (epoch seconds) the host was asked to close while a turn was running, or ``None``."""
    running = False
    for event in events:
        kind = event.get("type")
        if kind == "turn_started":
            running = True
        elif kind == "turn_finished":
            running = False
        elif kind == "host_state" and event.get("state") == "closing":
            if not running:
                return None
            try:
                return datetime.fromisoformat(str(event.get("ts")).replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
    return None
