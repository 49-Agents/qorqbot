"""The expert sessions' owner-only HTTP surface: ``/api/root/expert-agents/...``.

The shared transport hands every request under that prefix here (``transport/http.py``) after the dashboard's owner
identity and the Host/Origin checks; any ``Authorization`` header is refused here as the file routes refuse it, before
the store or the disk is touched. Nothing on this surface is a registered operation, so MCP never reaches it.

The session routes are the contract the expert agents screen is built against:

    GET  /classes                    the classes installed, the folders refused and the clients offered
    GET  /sessions                   {sessions, groups}: every session that is not archived, newest change first, and the
                                     classes the list is grouped by
    POST /sessions                   {class, provider?, name?} -> the row
    POST /sessions/<id>              {name?, state?, group?} -> the row
    POST /sessions/<id>/archive      the row, after its host is closed
    POST /sessions/<id>/seen         the row

The chat routes answer in the shapes the shared chat view reads, written down in ``HTTP.md`` beside this module. A read
never starts or resumes a host; a message opens the session when it has none, and then sends. History is the client's
own transcript file, projected by the agent chat's own projector (``history.py``).

A session's model and effort are its own choice, behind the same three routes the agent chat's model pill reads
(``native_chat/launch_options.py``, whose rules these follow):

    GET  /sessions/<id>/chat/options   {client, model, effort, default_model, default_effort, applied}
    POST /sessions/<id>/chat/options   {model?, effort?} (``null`` clears one) -> the same view, with ``applied``
    GET  /sessions/<id>/chat/models    {client, models, current}: the models the session's client reports

``client`` is the session's own client, fixed at creation (the runtime starts every session on the row's ``provider``): only
``model`` and ``effort`` change, and a model of the other client is refused with a sentence
(``managed_runtime.models``). They are stored on the session's row and validated as the agent chat's are
(``managed_runtime.options``); while the session's host is open, a set value is handed to it at once (the host's
``model`` command) and the view's ``applied`` says whether that happened, while a cleared value applies from the next
start, as does a value set while the host is closed (the row's own values are what an open starts with).

The parts this drives are the ``SessionStore`` and the ``ExpertRuntime``, both supplied by ``service.build``: nothing
here imports them, so a fake of each covers every route. ``start``/``stop`` run the runtime's ``tick`` on one service
thread, started with the other service threads (``service/runtime.py``), and with them the recording of the conversations
those clients keep beside Qorqbot (``recording.py``), which runs on its own thread so that a first run over a large folder
never holds a request.

Every POST is counted as session work until it has written its result (``native_chat/session_work.py``), as the agent
chat's are: the service's stop waits for it, and refuses a new one. A client that runs already is not counted: its host
outlives the service on purpose.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from datetime import datetime
from functools import partial
from pathlib import Path
from threading import Event, Thread
from urllib.parse import unquote_to_bytes

import anyio
from starlette.responses import StreamingResponse

from qorqut.native_chat import uploads
from qorqut.native_chat.contracts import PROVIDERS
from qorqut.native_chat.session_work import SessionWork
from qorqut.file_viewer.paths import escape_label, viewer_url
from qorqut.managed_runtime import models, options as stored_options
from qorqut.managed_runtime.state import now_iso
from qorqut_operations.contracts import DomainError, OperationResult
from qorqut.transport.http import check_body_length, checked_fields, read_json
from qorqut.transport.results import response
from qorqut_system import private_files

from . import history
from .store import WORK_DIRECTORY, is_found

LOG = logging.getLogger(__name__)
MAX_BODY = 8 * 1024              # the session routes' bodies are a few short fields
OPTION_FIELDS = ("model", "effort")   # all the owner may change of a session's launch: its client is fixed at creation
MAX_MESSAGE_BODY = 64 * 1024     # one message: its text and its idempotency key
POLL_SECONDS = 2.0               # how often an open change stream reads for something changed
HEARTBEAT_SECONDS = 15.0         # a stream says nothing is wrong this often even when nothing changed
TICK_SECONDS = 3.0               # how often the service thread reads the hosts' events
UPLOAD_FOLDER = "uploads"
_KEY = re.compile(r"[A-Za-z0-9._:-]{8,120}")
# A session's own id, as the store draws it (six characters of the tasks' alphabet): the path segment is
# checked here before it reaches the store or a folder name, as the agent chat checks its UUID.
_SESSION = re.compile(r"[23456789abcdefghjkmnpqrstuvwxyz]{6}")


class ExpertHttp:
    """The expert sessions' owner surface over the session store, the runtime and the installed classes.

    ``providers()`` is the service's own ``{"providers": [{id, name, ready}], "default_provider": ...}``
    (``service.py`` reads it from the existing client code); ``classes_root`` is ``<operations>/expert-agents``, whose
    ``loaded-classes`` the class loader reads and whose parent is the operations root the file viewer serves.
    ``recording`` is the part that keeps every conversation of that folder in the archive (``recording.py``); it is
    started and stopped with this surface's own thread."""

    def __init__(self, *, store, runtime, classes_root, providers, session_work=None, recording=None):
        self.store, self.runtime = store, runtime
        self.session_work = session_work or SessionWork()     # Chat's own in the service: its stop waits for what is counted
        self.classes_root, self.providers = Path(classes_root), providers
        self.recording = recording
        self.stop_event, self.thread = Event(), None
        self.interval = TICK_SECONDS

    # ----- the service thread ----------------------------------------------------------------------------------------

    def start(self):
        """Run the runtime's tick every ``interval`` seconds and record the conversations beside it. Idempotent, as the
        other service threads are."""
        if self.thread is not None and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = Thread(target=self._loop, name="qorqut-expert-agents", daemon=True)
        self.thread.start()
        if self.recording is not None:
            self.recording.start()

    def stop(self, timeout=5):
        """Stop the tick and prove it stopped; a tick still running is an unproven drain. The recording stops with it: a
        conversation it is capturing is finished, and no other one is started."""
        self.stop_event.set()
        if self.recording is not None:
            self.recording.stop(timeout)
        thread, self.thread = self.thread, None
        if thread is None:
            return
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError("Expert agents did not stop their tick")

    def _loop(self):
        try:
            self.runtime.resume_cut_turns()
        except Exception:  # noqa: BLE001 - a session left cut off waits for the owner, as before
            LOG.exception("The expert agents' resume after an update failed")
        retried = time.monotonic()
        while not self.stop_event.is_set():
            try:
                self.runtime.tick()
            except Exception:  # noqa: BLE001 - one failed tick never ends the service thread
                LOG.exception("The expert agents' tick failed")
            try:
                if self.runtime.owes_resumes() and time.monotonic() - retried >= self.runtime.RESUME_RETRY_SECONDS:
                    retried = time.monotonic()
                    self.runtime.retry_resumes()
            except Exception:  # noqa: BLE001 - a session left cut off waits for the owner, as before
                LOG.exception("The expert agents' resume after an update failed")
            self.stop_event.wait(self.interval)

    # ----- one request -----------------------------------------------------------------------------------------------

    async def _change(self, call):
        """Run the whole of one change the owner asks for in a worker thread, counted until it has written its result
        (``native_chat/session_work.py``): stopping the service waits for it. One change is one call, so the refusal while
        writes are closed always means that nothing was done."""
        return await anyio.to_thread.run_sync(partial(self.session_work.during, "expert-request", call))

    async def route(self, request, tail, request_id):
        """Answer one request; ``tail`` is the path after ``/api/root/expert-agents/``, already split.

        Every read and write of the store, the runtime and a transcript runs in a worker thread: opening a session
        waits for a client, and no request holds the event loop while it does."""
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "Expert agents are for the owner's dashboard")
        if len(tail) >= 2 and tail[0] == "sessions" and not _SESSION.fullmatch(tail[1]):
            raise DomainError("not_found", "Select an expert session")
        run = anyio.to_thread.run_sync
        if request.method == "GET":
            if tail == ["classes"]:
                return self._answer(await run(self._classes), request_id)
            if tail == ["sessions"]:
                return self._answer(await run(self._sessions), request_id)
            if len(tail) >= 3 and tail[0] == "sessions":
                session_id, rest = tail[1], tail[2:]
                if rest == ["chat"]:
                    return self._answer(await run(partial(self._chat_state, session_id,
                                                          _integer(request, "limit", history.DEFAULT_PAGE))), request_id)
                if rest == ["chat", "options"]:
                    return self._answer(await run(partial(self._options, session_id)), request_id)
                if rest == ["chat", "models"]:
                    return self._answer(await run(partial(self._models, session_id)), request_id)
                if rest == ["chat", "history"]:
                    before = _integer(request, "before")
                    if before is None:
                        raise DomainError("validation_error", "before is required")
                    return self._answer(await run(partial(self._older, session_id, before,
                                                          _integer(request, "limit", history.DEFAULT_PAGE))), request_id)
                if rest == ["chat", "events"]:
                    return await self._events(request, session_id)
            raise DomainError("not_found", "Expert agents endpoint is not registered")
        if request.method != "POST":
            raise DomainError("not_found", "Expert agents endpoint is not registered")
        if tail == ["sessions"]:
            body = await read_json(request, limit=MAX_BODY)
            checked_fields(body, {"class", "provider", "name"}, {"class"})
            provider = _text(body["provider"], "provider") if body.get("provider") is not None else await run(self._default_provider)
            if provider not in PROVIDERS:
                raise DomainError("validation_error", "provider must be claude or codex")
            name = _text(body["name"], "name", empty=True) if body.get("name") is not None else None
            return self._answer(await self._change(
                partial(self._created, _text(body["class"], "class"), provider, name)), request_id)
        if len(tail) >= 2 and tail[0] == "sessions":
            session_id, rest = tail[1], tail[2:]
            if not rest:
                body = await read_json(request, limit=MAX_BODY)
                checked_fields(body, {"name", "state", "group"})

                def edit():
                    row = None
                    if "name" in body:
                        row = self.store.rename(session_id, _text(body["name"], "name", empty=True))
                    if "state" in body:
                        row = self.store.set_state(session_id, _text(body["state"], "state"))
                    if "group" in body:
                        row = self.store.set_group(session_id, body["group"])
                    return self._present(row if row is not None else self.store.get(session_id))
                return self._answer(await self._change(edit), request_id)
            if rest == ["archive"]:
                def archive():
                    self.runtime.close(session_id)      # first: an archived session leaves nothing running behind it
                    return self._present(self.store.archive(session_id))
                return self._answer(await self._change(archive), request_id)
            if rest == ["seen"]:
                return self._answer(await self._change(partial(self._seen, session_id)), request_id)
            if rest == ["chat", "options"]:
                return await self._change_options(request, session_id, request_id)
            if rest == ["chat", "messages"]:
                return await self._message(request, session_id, request_id)
            if rest == ["chat", "interrupt"]:
                await self._change(partial(self.runtime.interrupt, session_id))
                status = await run(partial(self._status, session_id))
                return self._answer({"stopped": True, "working": bool(status.get("turn_running"))}, request_id)
            if rest == ["chat", "attachments"]:
                return await self._attachment(request, session_id, request_id)
        raise DomainError("not_found", "Expert agents endpoint is not registered")

    # ----- session routes --------------------------------------------------------------------------------------------

    def _classes(self) -> dict:
        """The classes the loader accepts, the folders it refused and the clients this installation offers."""
        valid, refused = _classes_module().load(self.classes_root)
        offered = self.providers()
        return {"classes": [{"id": item.id, "title": item.title, "description": item.description} for item in valid],
                "refused": list(refused), "providers": list(offered["providers"]),
                "default_provider": offered["default_provider"]}

    def _sessions(self) -> dict:
        """Every session that is not archived, newest change first, each with what the screen's row and dot read; and the
        groups the list is drawn in, in the order the classes were loaded."""
        rows = [row for row in self.store.list(include_archived=False)]
        rows.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
        return {"sessions": [self._present(row) for row in rows], "groups": self._groups()}

    def _groups(self) -> list:
        """The classes this installation loaded, in the loader's own order: the list's group headers."""
        valid, _refused = _classes_module().load(self.classes_root)
        return [{"id": item.id, "title": item.title} for item in valid]

    def _created(self, class_id, provider, name) -> dict:
        """Create one session and answer the row the list will draw, not the store's own bare record."""
        return self._present(self.store.create(class_id, provider, name))

    def _seen(self, session_id) -> dict:
        """Mark the newest reply seen and answer the row the screen draws, so its unread dot goes from this answer."""
        return self._present(self.store.mark_seen(session_id, _now()))

    def _default_provider(self) -> str:
        offered = self.providers()
        provider = offered.get("default_provider") if isinstance(offered, dict) else None
        return provider if provider in PROVIDERS else PROVIDERS[0]

    def _present(self, row, status=None) -> dict:
        """One row as the screen reads it: the store's own fields, the attention dot and the session's state, and what the
        grouped list needs to draw it: where it came from, which group it belongs to, the name it reads as, its folder,
        when it was last active, whether it may be moved, and which other client holds it now."""
        status = self._status(row["id"]) if status is None else status
        return {**row, "unread": _unread(row), "open": bool(status.get("open")),
                "turn_running": bool(status.get("turn_running")), "origin": "found" if is_found(row) else "own",
                "group": _group_of(row), "display_name": _display_name(row), "folder": self._folder(row),
                "active_at": _active_at(row), "movable": _movable(row), "elsewhere": self._elsewhere(row["id"])}

    def _status(self, session_id) -> dict:
        """What the runtime says about the session now; one it cannot read is a closed session, never an error page."""
        try:
            found = self.runtime.status(session_id)
        except Exception:  # noqa: BLE001 - the session is shown as closed rather than failing the whole read
            LOG.debug("The expert session status is unavailable for %s", session_id, exc_info=True)
            return {}
        return found if isinstance(found, dict) else {}

    def _elsewhere(self, session_id) -> dict | None:
        """The other client that holds the session's conversation now (``{app, busy}``), or None. A runtime that cannot
        answer is one with no other client."""
        try:
            found = self.runtime.elsewhere(session_id)
        except Exception:  # noqa: BLE001 - the row is drawn without it rather than failing the whole read
            return None
        return found if isinstance(found, dict) else None

    # ----- the model and effort --------------------------------------------------------------------------------------

    def _options(self, session_id) -> dict:
        """The model and effort the session starts with, as the agent chat's own options route answers them."""
        return self._options_view(self.store.get(session_id))

    def _options_view(self, row, applied=False) -> dict:
        """The options view of one row: what is stored (``null`` = not set), the client's defaults for a field that is
        not, and whether a value set just now reached the session's open host."""
        client = _client(row)
        default_model, default_effort = self._default_options(row)
        return {"client": client, "model": row.get("model"), "effort": row.get("effort"),
                "default_model": default_model, "default_effort": default_effort, "applied": bool(applied)}

    def _models(self, session_id) -> dict:
        """The models and efforts the session's client reports, and the model and effort it uses when nothing is chosen.

        A conversation found on disk that has no model of its own runs on the model its transcript used last, so the pill
        is told that model, by the same rule the start uses."""
        from qorqut.managed_runtime import model_catalog
        row = self.store.get(session_id)
        client = _client(row)
        found = (model_catalog.catalog(client) or {}) if client in PROVIDERS else {}
        current = dict(found.get("current") or model_catalog.NO_CURRENT)
        if is_found(row) and not row.get("model"):
            model, _effort = self._default_options(row)
            if model:
                current["model"] = model
        return {"client": client, "models": found.get("models") or [], "current": current}

    def _default_options(self, row) -> tuple:
        """The model and effort a session of this row starts with when nothing is stored, from the runtime's own rule:
        the transcript's last model for a conversation found on disk, else the role's default."""
        if _client(row) not in PROVIDERS:
            return None, None
        try:
            found = self.runtime.option_defaults(row)
        except Exception:  # noqa: BLE001 - a default that cannot be read is no default
            return None, None
        model, effort = found if isinstance(found, (tuple, list)) and len(found) == 2 else (None, None)
        return (model if isinstance(model, str) and model else None,
                effort if isinstance(effort, str) and effort else None)

    async def _change_options(self, request, session_id, request_id):
        """Store the owner's model and/or effort, hand a set value to an open host, and answer the options view."""
        body = await read_json(request, limit=MAX_BODY)
        checked_fields(body, OPTION_FIELDS)
        return self._answer(await self._change(partial(self._set_options, session_id, body)), request_id)

    def _set_options(self, session_id, body) -> dict:
        """The session's stored model and/or effort (``null`` clears one), validated as the agent chat's options route
        validates them; a model of the other client is refused with a sentence. The client itself cannot change: it is
        fixed at creation. A value that is set reaches the session's open host at once, a cleared one the next start."""
        row = self.store.get(session_id)       # a session this installation does not know is not found before any write
        client = _client(row)
        changes = {}
        for field in OPTION_FIELDS:
            if field in body:
                try:
                    changes[field] = stored_options._valid(field, body[field])
                except stored_options.OptionsError as error:
                    raise DomainError(error.code, str(error)) from None
        # The model the session would use once this change is in: the one set here, else the one already stored.
        model = changes["model"] if "model" in changes else row.get("model")
        if model and not models.fits(client, model):
            raise DomainError("validation_error", models.mismatch_text(client, model, _who(row)))
        if changes:
            row = self.store.set_options(session_id, changes)
        try:
            applied = self.runtime.apply_options(session_id, changes.get("model"), changes.get("effort"))
        except Exception:  # noqa: BLE001 - a host that could not be told starts on the stored value next time
            applied = False
        return self._options_view(row, applied)

    # ----- chat routes -----------------------------------------------------------------------------------------------

    def _chat_state(self, session_id, limit=history.DEFAULT_PAGE) -> dict:
        """The session and the newest page of its conversation, as the shared chat view reads them.

        A found conversation another client holds is shown from its own transcript, and reads as working while that client
        answers it, so a conversation held elsewhere is followed live rather than read as idle."""
        row = self.store.get(session_id)
        status = self._status(session_id)
        held = self._elsewhere(session_id)
        entries, older = self._entries(row, None, limit)
        return {"session": self._present(row, status), "state": "live" if status.get("open") else "offline",
                "provider": _client(row), "conversation_id": status.get("conversation_id") or row.get("conversation_id"),
                "working": bool(status.get("turn_running")) or bool(held and held.get("busy")),
                "activity": status.get("activity"), "entries": entries, "older": older}

    def _older(self, session_id, before, limit=history.DEFAULT_PAGE) -> dict:
        """The page before the one the caller already holds."""
        entries, older = self._entries(self.store.get(session_id), before, limit)
        return {"entries": entries, "older": older}

    def _entries(self, row, before, limit) -> tuple[list, int | None]:
        """One page of the session's conversation from the client's own transcript file."""
        located = self._transcript(row)
        client = located.get("client") or _client(row)
        if not located.get("path") or client not in PROVIDERS:
            return [], None
        found = history.read(client, located.get("conversation_id") or row.get("conversation_id"), located["path"],
                             before=before, limit=limit)
        return found["entries"], found["older"]

    def _transcript(self, row) -> dict:
        """Where the conversation is: the host's own record once a Qorqbot host wrote one, else the file a found
        conversation lives in, which is how one another client holds is read at all."""
        located = history.location(self._runtime_root(), row["uuid"])
        if located.get("path") or not is_found(row):
            return located
        return {"client": _client(row), "conversation_id": row.get("conversation_id"), "path": row.get("path")}

    async def _message(self, request, session_id, request_id):
        """Open the session when it has none, then send the message; answers the chat state and the message's uuid."""
        body = await read_json(request, limit=MAX_MESSAGE_BODY)
        checked_fields(body, {"text", "idempotency_key"}, {"text", "idempotency_key"})
        text, key = body["text"], body["idempotency_key"]
        if not isinstance(text, str) or not text.strip():
            raise DomainError("validation_error", "A message needs its text")
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise DomainError("validation_error", "An idempotency key of 8-120 characters is required")
        # The same key in the same session names the same message, so a retried request is not sent twice by the client.
        message_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([session_id, key], separators=(",", ":"))))

        def deliver():
            # The session is named by the path: one this installation does not know is not found before anything opens.
            self.store.get(session_id)
            opened = not self._status(session_id).get("open")
            if opened:
                self.runtime.open(session_id)
            self.runtime.send(session_id, text, message_uuid)
            return opened
        opened = await self._change(deliver)
        answer = await anyio.to_thread.run_sync(partial(self._chat_state, session_id))
        return self._answer({**answer, "message_uuid": message_uuid, "created": opened}, request_id)

    async def _attachment(self, request, session_id, request_id):
        """Save one file into the session's own ``uploads/`` folder and answer the reference the composer appends.

        The request is the existing chat attachment's: the raw bytes as the body, ``X-File-Name`` and
        ``Idempotency-Key`` as headers. The store, the size and the name are checked before any byte is read; a retry
        with the same key and the same bytes reuses the saved file, and different bytes under one key are a conflict."""
        run = anyio.to_thread.run_sync
        await run(partial(self.store.get, session_id))
        encoded = request.headers.get("x-file-name", "")
        try:
            name = unquote_to_bytes(encoded).decode("utf-8")
        except UnicodeError:
            raise DomainError("validation_error", "The filename is invalid") from None
        key = request.headers.get("idempotency-key")
        uploads.validate(key, name, b"")
        check_body_length(request, uploads.MAX_BYTES)
        body, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > uploads.MAX_BYTES:
                raise DomainError("payload_too_large", "Files must be 25 MB or smaller")
            body.append(chunk)
        return self._answer(await self._change(partial(self._save, session_id, key, name, b"".join(body))), request_id)

    def _save(self, session_id, key, name, data) -> dict:
        """Save one attachment into the session's own uploads folder and answer what the composer appends: an own
        session's is in its work folder, a found conversation's is ``<expert-agents>/uploads/<id>/``, because nothing is
        written into the folder that conversation runs in."""
        uploads.validate(key, name, data)
        filename = re.sub(r"[%<>]", "_", name)      # what the existing uploads keep from a Markdown target
        folder = self._open_uploads(session_id)
        try:
            if uploads.read(folder, filename, uploads.MAX_BYTES) is None:
                try:
                    private_files.create_entry(folder, filename, data)
                except FileExistsError:         # written by a retry that raced this one
                    pass
                private_files.sync_folder(folder)
            if uploads.read(folder, filename, uploads.MAX_BYTES) != data:
                raise DomainError("idempotency_conflict", "This upload key already belongs to another file")
        except OSError as error:
            raise DomainError("file_unavailable", "The attachment could not be saved in the session's work folder") from error
        finally:
            folder.close()
        path = self._uploads_folder(session_id) / filename
        try:
            relative = path.relative_to(self._operations()).as_posix()
        except ValueError:                      # a work folder outside this instance has no viewer link
            relative = None
        return {"name": name, "size": len(data), "path": str(path),
                "url": viewer_url(path=relative) if relative is not None else None,
                "reference": f"[{escape_label(name)}](<{path}>)"}

    def _open_uploads(self, session_id):
        """The session's ``uploads`` folder, created private."""
        folder = self._uploads_folder(session_id)
        try:
            private_files.make_folder_path(folder, mode=0o700, parents=True)
            return private_files.open_folder(folder)
        except OSError as error:
            raise DomainError("file_unavailable", "The session's work folder is unavailable") from error

    def _uploads_folder(self, session_id) -> Path:
        """Where one session's attachments belong: its own work folder, or for a conversation found on disk the
        installation's ``expert-agents/uploads/<id>/``."""
        row = self.store.get(session_id)
        if is_found(row):
            return self.classes_root / UPLOAD_FOLDER / str(row["id"])
        return Path(self.store.work_folder(session_id)) / UPLOAD_FOLDER

    async def _events(self, request, session_id):
        """Server-sent events: one ``changed`` event whenever anything about the session changed.

        The stream carries no history of its own (a page reads its state fresh), so it has no cursor to replay: it
        reports the change it sees and the page then reads ``GET .../chat``. A heartbeat says the stream is alive."""
        from ..transport.http import STOPPING   # set when the service is asked to stop; the stream ends instead of holding it

        await anyio.to_thread.run_sync(partial(self.store.get, session_id))
        run = anyio.to_thread.run_sync

        async def stream():
            seen, beat = None, time.monotonic()
            try:
                while not STOPPING.is_set() and not await request.is_disconnected():
                    found = await run(partial(self._fingerprint, session_id))
                    if seen is not None and found != seen:
                        yield b"event: changed\ndata: " + json.dumps(found, separators=(",", ":")).encode() + b"\n\n"
                        beat = time.monotonic()
                    seen = found
                    if time.monotonic() - beat >= HEARTBEAT_SECONDS:
                        yield b": heartbeat\n\n"
                        beat = time.monotonic()
                    await anyio.sleep(POLL_SECONDS)
            except DomainError:
                yield b"event: done\ndata: {}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    def _fingerprint(self, session_id) -> dict:
        """Everything a chat page shows that can change without this process: the row, the host, the transcript and the
        other client that holds the conversation. A held conversation's turn ends and its client closes without a byte
        written, so without it the page keeps showing that turn and that client."""
        row = self.store.get(session_id)
        status = self._status(session_id)
        held = self._elsewhere(session_id)
        located = self._transcript(row)
        try:
            info = os.stat(located["path"]) if located.get("path") else None
        except OSError:
            info = None
        return {"kind": "changed", "state": "live" if status.get("open") else "offline",
                "working": bool(status.get("turn_running")) or bool(held and held.get("busy")),
                "elsewhere": held, "activity": status.get("activity"), "session_state": row.get("state"),
                "updated_at": row.get("updated_at"), "unread": _unread(row),
                "transcript": {"exists": info is not None, "size": info.st_size if info is not None else 0,
                               "mtime": info.st_mtime_ns if info is not None else 0}}

    # ----- paths and answers -----------------------------------------------------------------------------------------

    def _operations(self) -> Path:
        """The operations root this instance serves: ``<operations>/expert-agents`` is the classes' and store's root."""
        return self.classes_root.parent

    def _runtime_root(self) -> Path:
        """Where each session's host state lives: ``<operations>/.runtime/expert-agents``."""
        return self._operations() / ".runtime" / "expert-agents"

    def _folder(self, row) -> str:
        """The session's work folder relative to the operations root, which is what the screen's file pane reads: an own
        session's prepared folder, or the folder a found conversation ran in."""
        if not is_found(row):
            return f"expert-agents/{WORK_DIRECTORY}/{row['class']}/{row['id']}"
        parts = _relative_parts(row.get("cwd"), self._operations())
        return "/".join(parts) if parts is not None else str(row.get("cwd") or "")

    def _answer(self, data, request_id):
        result = response(OperationResult.ok(data, request_id=request_id))
        result.headers["Cache-Control"] = "private, no-store"
        return result


# ----- module helpers ----------------------------------------------------------------------------------------------------

def _classes_module():
    """The class loader (``expert_agents/classes.py``), imported where it is used: nothing else here needs it, and the
    tests supply their own."""
    from . import classes
    return classes


def _integer(request, name, default=None, *, minimum=0):
    raw = request.query_params.get(name)
    if raw is None:
        return default
    if not re.fullmatch(r"[0-9]{1,12}", raw) or int(raw) < minimum:
        raise DomainError("validation_error", f"{name} must be a non-negative integer")
    return int(raw)


def _text(value, field, *, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise DomainError("validation_error", f"{field} must be text", field_errors={field: "text"})
    return value


def _client(row):
    """The session's own client, fixed at creation (or, for a conversation found on disk, the client that wrote it); None
    for one the installation cannot run."""
    provider = row.get("provider") or row.get("client")
    return provider if provider in PROVIDERS else None


def _group_of(row):
    """The class whose group the row is drawn in: an own session's class, or the class of the folder a found one ran in;
    the class the owner moved it to; and null for the group of everything else."""
    if not is_found(row):
        return row.get("class")
    return row.get("class") or row.get("group")


def _display_name(row) -> str:
    """The name a row reads as: the owner's, else the client's title (or the name it gave itself), else the first thing a
    person typed in it, else Untitled."""
    name = str(row.get("name") or "").strip()
    if name:
        return name
    if is_found(row):
        for field in ("title", "first_message"):
            value = str(row.get(field) or "").strip()
            if value:
                return value
    return "Untitled"


def _active_at(row):
    """The newest of the row's activity stamps, compared as instants: a transcript writes a shorter ISO form than the
    store does, so their text is not compared."""
    newest, newest_at = None, None
    for value in (row.get("last_active_at"), row.get("last_reply_at"), row.get("created_at")):
        instant = _instant(value)
        if instant is not None and (newest_at is None or instant > newest_at):
            newest, newest_at = value, instant
    return newest


def _instant(value):
    """One ISO timestamp as an instant, or None when it is not one."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _movable(row) -> bool:
    """Whether the owner may move the row to a class: only a conversation found in no class folder has a place to move
    from and a group to choose."""
    return is_found(row) and row.get("class") is None


def _relative_parts(path, ancestor):
    """The names below ``ancestor`` of ``path``, matched by ``samefile`` on the way up (``found.py``), or None."""
    from . import found
    return found.relative_parts(path, ancestor)


def _who(row) -> str:
    """How a refusal names the session: its own name when it has one, else "this session"."""
    name = row.get("name")
    return name if isinstance(name, str) and name.strip() else "this session"


def _unread(row) -> bool:
    """The attention dot: a reply arrived after the owner last saw the session."""
    last, seen = row.get("last_reply_at"), row.get("seen_at")
    return bool(last) and (not seen or str(last) > str(seen))


def _now() -> str:
    """The store's own timestamps, as the managed runtime writes them."""
    return now_iso()


__all__ = ["ExpertHttp"]