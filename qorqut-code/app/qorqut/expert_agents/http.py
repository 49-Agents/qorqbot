from __future__ import annotations

from functools import partial
import json
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import unquote_to_bytes
import uuid

import anyio
from starlette.responses import StreamingResponse

from qorqut.file_viewer.paths import escape_label, viewer_url
from qorqut.managed_runtime import models, options as stored_options
from qorqut.managed_runtime.state import now_iso
from qorqut.native_chat import uploads
from qorqut.native_chat.contracts import PROVIDERS
from qorqut.native_chat.session_work import SessionWork
from qorqut.transport.http import check_body_length, checked_fields, read_json
from qorqut.transport.results import response
from qorqut_operations.contracts import DomainError, OperationResult
from qorqut_system import private_files

from . import history
from .common import attempt, instant, invalid, label, mapping, words
from .loop import ServiceLoop
from .store import SESSION_ID, WORK_DIRECTORY, is_found

LOG = logging.getLogger(__name__)
MAX_BODY = 8 * 1024
MAX_MESSAGE_BODY = 64 * 1024
OPTION_FIELDS = ("model", "effort")
POLL_SECONDS = 2.0
HEARTBEAT_SECONDS = 15.0
TICK_SECONDS = 3.0
_KEY = re.compile(r"[A-Za-z0-9._:-]{8,120}")


class ExpertHttp(ServiceLoop):
    """The owner's routes under ``/api/root/expert-agents/`` (``HTTP.md``) and the thread that ticks the runtime.
    ``classes_root`` is ``<operations>/expert-agents``; ``providers()`` answers ``{providers, default_provider}``."""

    def __init__(self, *, store, runtime, classes_root, providers, session_work=None, recording=None):
        super().__init__("qorqut-expert-agents", TICK_SECONDS)
        self.store, self.runtime = store, runtime
        self.session_work = session_work or SessionWork()
        self.classes_root, self.providers = Path(classes_root), providers
        self.recording = recording

    def start(self):
        if self.alive():
            return
        super().start()
        if self.recording is not None:
            self.recording.start()

    def stop(self, timeout=5):
        self.stop_event.set()
        if self.recording is not None:
            self.recording.stop(timeout)
        if not self.halt(timeout):
            raise TimeoutError("Expert agents did not stop their tick")

    def _loop(self):
        def guarded(call, problem="The expert agents' resume after an update failed"):
            try:
                call()
            except Exception:  # noqa: BLE001 - one failure never ends the service thread
                LOG.exception(problem)

        def retry():
            nonlocal retried
            if self.runtime.owes_resumes() and time.monotonic() - retried >= self.runtime.RESUME_RETRY_SECONDS:
                retried = time.monotonic()
                self.runtime.retry_resumes()

        guarded(lambda: self.runtime.resume_cut_turns())
        retried = time.monotonic()
        while not self.stop_event.is_set():
            guarded(lambda: self.runtime.tick(), "The expert agents' tick failed")
            guarded(retry)
            self.stop_event.wait(self.interval)

    async def _change(self, call):
        return await _run(self.session_work.during, "expert-request", call)

    async def route(self, request, tail, request_id):
        """``tail`` is the path below the prefix, split. Reads and changes run in a worker thread."""
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "Expert agents are for the owner's dashboard")
        if len(tail) >= 2 and tail[0] == "sessions" and not SESSION_ID.fullmatch(tail[1]):
            raise DomainError("not_found", "Select an expert session")
        match (request.method, *tail):
            case ("GET", "classes"):
                data = await _run(self._classes)
            case ("GET", "sessions"):
                data = await _run(self._sessions)
            case ("GET", "sessions", session_id, "chat"):
                data = await _run(self._chat_state, session_id, _integer(request, "limit", history.DEFAULT_PAGE))
            case ("GET", "sessions", session_id, "chat", "options"):
                data = await _run(lambda: self._options_view(self.store.get(session_id)))
            case ("GET", "sessions", session_id, "chat", "models"):
                data = await _run(self._models, session_id)
            case ("GET", "sessions", session_id, "chat", "history"):
                before = _integer(request, "before")
                if before is None:
                    raise invalid("before is required")
                limit = _integer(request, "limit", history.DEFAULT_PAGE)
                data = await _run(lambda: self._page(self.store.get(session_id), before, limit))
            case ("GET", "sessions", session_id, "chat", "events"):
                return await self._events(request, session_id)
            case ("POST", "sessions"):
                data = await self._create(request)
            case ("POST", "sessions", session_id):
                data = await self._edit(request, session_id)
            case ("POST", "sessions", session_id, "archive"):
                data = await self._change(partial(self._archive, session_id))
            case ("POST", "sessions", session_id, "seen"):
                data = await self._change(lambda: self._present(self.store.mark_seen(session_id, now_iso())))
            case ("POST", "sessions", session_id, "chat", "options"):
                body = await _body(request, OPTION_FIELDS)
                data = await self._change(partial(self._set_options, session_id, body))
            case ("POST", "sessions", session_id, "chat", "messages"):
                data = await self._message(request, session_id)
            case ("POST", "sessions", session_id, "chat", "interrupt"):
                await self._change(partial(self.runtime.interrupt, session_id))
                data = {"stopped": True, "working": bool((await _run(self._status, session_id)).get("turn_running"))}
            case ("POST", "sessions", session_id, "chat", "attachments"):
                data = await self._attachment(request, session_id)
            case _:
                raise DomainError("not_found", "Expert agents endpoint is not registered")
        result = response(OperationResult.ok(data, request_id=request_id))
        result.headers["Cache-Control"] = "private, no-store"
        return result

    def _classes(self):
        valid, refused = _classes_module().load(self.classes_root)
        offered = self.providers()
        return {"classes": [{"id": item.id, "title": item.title, "description": item.description} for item in valid],
                "refused": list(refused), "providers": list(offered["providers"]),
                "default_provider": offered["default_provider"]}

    def _sessions(self) -> dict:
        rows = sorted(self.store.list(include_archived=False), key=lambda row: str(row.get("updated_at") or ""), reverse=True)
        return {"sessions": [self._present(row) for row in rows],
                "groups": [{"id": item.id, "title": item.title} for item in _classes_module().load(self.classes_root)[0]]}

    def _present(self, row, status=None) -> dict:
        status, found = self._status(row["id"]) if status is None else status, is_found(row)
        return {**row, "unread": _unread(row), "open": bool(status.get("open")),
                "turn_running": bool(status.get("turn_running")), "origin": "found" if found else "own",
                "group": row.get("class") or (row.get("group") if found else None),
                "display_name": label(row, ("name", "title", "first_message") if found else ("name",), "Untitled"),
                "folder": self._folder(row, found),
                "active_at": _active_at(row), "movable": found and row.get("class") is None,
                "elsewhere": self._elsewhere(row["id"])}

    def _status(self, session_id):
        try:
            return mapping(self.runtime.status(session_id))
        except Exception:  # noqa: BLE001
            LOG.debug("The expert session status is unavailable for %s", session_id, exc_info=True)
            return {}

    def _elsewhere(self, session_id) -> dict | None:
        found = attempt(None, lambda: self.runtime.elsewhere(session_id))
        return found if isinstance(found, dict) else None

    def _folder(self, row, found):
        if not found:
            return f"expert-agents/{WORK_DIRECTORY}/{row['class']}/{row['id']}"
        from .found import relative_parts
        parts = relative_parts(row.get("cwd"), self.classes_root.parent)
        return str(row.get("cwd") or "") if parts is None else "/".join(parts)

    async def _create(self, request):
        body = await _body(request, {"class", "provider", "name"}, {"class"})
        if body.get("provider") is not None:
            provider = _text(body["provider"], "provider")
        else:
            provider = mapping(await _run(self.providers)).get("default_provider")
            provider = provider if provider in PROVIDERS else PROVIDERS[0]
        if provider not in PROVIDERS:
            raise invalid("provider must be claude or codex")
        name = None if body.get("name") is None else _text(body["name"], "name", empty=True)
        class_id = _text(body["class"], "class")
        return await self._change(lambda: self._present(self.store.create(class_id, provider, name)))

    async def _edit(self, request, session_id):
        body = await _body(request, {"name", "state", "group"})

        def edit():
            row = None
            if "name" in body:
                row = self.store.rename(session_id, _text(body["name"], "name", empty=True))
            if "state" in body:
                row = self.store.set_state(session_id, _text(body["state"], "state"))
            if "group" in body:
                row = self.store.set_group(session_id, body["group"])
            return self._present(self.store.get(session_id) if row is None else row)
        return await self._change(edit)

    def _archive(self, session_id):
        self.runtime.close(session_id)    # first: an archived session leaves nothing running behind it
        return self._present(self.store.archive(session_id))

    def _options_view(self, row, applied=False):
        model, effort = self._default_options(row)
        return {"client": _client(row), "model": row.get("model"), "effort": row.get("effort"),
                "default_model": model, "default_effort": effort, "applied": bool(applied)}

    def _default_options(self, row):
        found = attempt(None, lambda: self.runtime.option_defaults(row)) if _client(row) else None
        return tuple(map(words, found)) if isinstance(found, (tuple, list)) and len(found) == 2 else (None, None)

    def _models(self, session_id):
        from qorqut.managed_runtime import model_catalog
        row = self.store.get(session_id)
        client = _client(row)
        found = client and model_catalog.catalog(client) or {}
        current = dict(found.get("current") or model_catalog.NO_CURRENT)
        if is_found(row) and not row.get("model"):    # it runs on the model its transcript used last
            model, _ = self._default_options(row)
            current.update({"model": model} if model else {})
        return {"client": client, "models": found.get("models") or [], "current": current}

    def _set_options(self, session_id, body):
        """None clears a value; one that is set reaches an open host at once, a cleared one the next start."""
        row = self.store.get(session_id)
        try:
            changes = {field: stored_options._valid(field, body[field]) for field in OPTION_FIELDS if field in body}
        except stored_options.OptionsError as error:
            raise DomainError(error.code, str(error)) from None
        client, model = _client(row), changes.get("model", row.get("model"))
        if model and not models.fits(client, model):
            name = row.get("name")
            who = name if isinstance(name, str) and name.strip() else "this session"
            raise invalid(models.mismatch_text(client, model, who))
        if changes:
            row = self.store.set_options(session_id, changes)
        return self._options_view(row, attempt(False, lambda: self.runtime.apply_options(
            session_id, changes.get("model"), changes.get("effort"))))

    def _live(self, session_id):
        status, held = self._status(session_id), self._elsewhere(session_id)
        return status, held, {"state": "live" if status.get("open") else "offline", "activity": status.get("activity"),
                              "working": bool(status.get("turn_running") or held and held.get("busy"))}

    def _chat_state(self, session_id, limit=history.DEFAULT_PAGE):
        row = self.store.get(session_id)
        status, _, live = self._live(session_id)
        page = self._page(row, None, limit)
        return {"session": self._present(row, status), "state": live["state"], "provider": _client(row),
                "conversation_id": status.get("conversation_id") or row.get("conversation_id"),
                "working": live["working"], "activity": live["activity"], **page}

    def _page(self, row, before, limit):
        located = self._transcript(row)
        client = located.get("client") or _client(row)
        if not located.get("path") or client not in PROVIDERS:
            return {"entries": [], "older": None}
        return history.read(client, located.get("conversation_id") or row.get("conversation_id"), located["path"],
                            before=before, limit=limit)

    def _transcript(self, row):
        located = history.location(self.classes_root.parent / ".runtime" / "expert-agents", row["uuid"])
        if located.get("path") or not is_found(row):
            return located
        return {"client": _client(row), "conversation_id": row.get("conversation_id"), "path": row.get("path")}

    async def _message(self, request, session_id):
        fields = {"text", "idempotency_key"}
        body = await _body(request, fields, fields, MAX_MESSAGE_BODY)
        text, key = body["text"], body["idempotency_key"]
        if not isinstance(text, str) or not text.strip():
            raise invalid("A message needs its text")
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise invalid("An idempotency key of 8-120 characters is required")
        # The same key in the same session is the same message, so a retried request is not sent twice.
        message_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([session_id, key], separators=(",", ":"))))

        def deliver():
            self.store.get(session_id)    # an unknown session is refused before anything opens
            closed = not self._status(session_id).get("open")
            if closed:
                self.runtime.open(session_id)
            self.runtime.send(session_id, text, message_uuid)
            return closed
        created = await self._change(deliver)
        return {**await _run(self._chat_state, session_id), "message_uuid": message_uuid, "created": created}

    async def _attachment(self, request, session_id):
        await _run(self.store.get, session_id)
        try:
            name = unquote_to_bytes(request.headers.get("x-file-name", "")).decode("utf-8")
        except UnicodeError:
            raise invalid("The filename is invalid") from None
        key = request.headers.get("idempotency-key")
        uploads.validate(key, name, b"")
        check_body_length(request, uploads.MAX_BYTES)
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > uploads.MAX_BYTES:
                raise DomainError("payload_too_large", "Files must be 25 MB or smaller")
        return await self._change(partial(self._save, session_id, key, name, bytes(data)))

    def _save(self, session_id, key, name, data):
        uploads.validate(key, name, data)
        filename = re.sub(r"[%<>]", "_", name)
        row = self.store.get(session_id)
        # Nothing is written into the folder a found conversation runs in.
        uploaded = (self.classes_root / "uploads" / str(row["id"]) if is_found(row)
                    else Path(self.store.work_folder(session_id)) / "uploads")
        try:
            private_files.make_folder_path(uploaded, mode=0o700, parents=True)
            folder = private_files.open_folder(uploaded)
        except OSError as error:
            raise DomainError("file_unavailable", "The session's work folder is unavailable") from error
        try:
            if uploads.read(folder, filename, uploads.MAX_BYTES) is None:
                try:
                    private_files.create_entry(folder, filename, data)
                except FileExistsError:    # written by a retry that raced this one
                    pass
                private_files.sync_folder(folder)
            if uploads.read(folder, filename, uploads.MAX_BYTES) != data:
                raise DomainError("idempotency_conflict", "This upload key already belongs to another file")
        except OSError as error:
            raise DomainError("file_unavailable", "The attachment could not be saved in the session's work folder") from error
        finally:
            folder.close()
        path, operations = uploaded / filename, self.classes_root.parent
        url = viewer_url(path=path.relative_to(operations).as_posix()) if path.is_relative_to(operations) else None
        return {"name": name, "size": len(data), "path": str(path), "url": url,
                "reference": f"[{escape_label(name)}](<{path}>)"}

    async def _events(self, request, session_id):
        """Server-sent events without history: ``changed`` whenever anything the page shows changed, ``done`` at the end."""
        from ..transport.http import STOPPING

        await _run(self.store.get, session_id)

        async def stream():
            seen, beat = None, time.monotonic()
            try:
                while not STOPPING.is_set() and not await request.is_disconnected():
                    found = await _run(self._fingerprint, session_id)
                    if seen not in (None, found):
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

    def _fingerprint(self, session_id):
        row = self.store.get(session_id)
        _, held, live = self._live(session_id)
        path = self._transcript(row).get("path")
        try:
            info = os.stat(path) if path else None
        except OSError:
            info = None
        return {"kind": "changed", "state": live["state"], "working": live["working"], "elsewhere": held,
                "activity": live["activity"], "session_state": row.get("state"), "updated_at": row.get("updated_at"),
                "unread": _unread(row), "transcript": {"exists": info is not None, "size": info.st_size if info else 0,
                                                      "mtime": info.st_mtime_ns if info else 0}}


def _unread(row) -> bool:
    last, seen = row.get("last_reply_at"), row.get("seen_at")
    return bool(last) and (not seen or str(last) > str(seen))


async def _run(call, *args):
    return await anyio.to_thread.run_sync(partial(call, *args))


def _classes_module():
    from . import classes
    return classes


async def _body(request, allowed, required=(), limit=MAX_BODY):
    body = await read_json(request, limit=limit)
    checked_fields(body, allowed, required)
    return body


def _integer(request, name, default=None):
    raw = request.query_params.get(name)
    if raw is None:
        return default
    if not re.fullmatch(r"[0-9]{1,12}", raw):
        raise invalid(f"{name} must be a non-negative integer")
    return int(raw)


def _text(value, field, *, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise invalid(f"{field} must be text", field_errors={field: "text"})
    return value


def _client(row):
    client = row.get("provider") or row.get("client")
    return client if client in PROVIDERS else None


def _active_at(row):
    """Compared as instants, because the stamps' ISO forms differ."""
    stamps = [(moment, value) for value in map(row.get, ("last_active_at", "last_reply_at", "created_at"))
              if (moment := instant(value.strip() if isinstance(value, str) else value)) is not None]
    return max(stamps, key=lambda stamp: stamp[0])[1] if stamps else None
