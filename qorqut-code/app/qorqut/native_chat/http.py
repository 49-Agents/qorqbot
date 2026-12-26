from __future__ import annotations

from functools import partial
import json
from operator import attrgetter
import re
import time
from urllib.parse import unquote_to_bytes

import anyio
from starlette.responses import StreamingResponse

from qorqut_operations.contracts import DomainError, OperationResult
from qorqut.managed_runtime import mode
from qorqut.transport.call_timing import run_sync
from qorqut.transport.http import check_body_length, checked_fields, read_json
from qorqut.transport.results import response

from . import commands, launch_options, stream_wake, uploads
from .contracts import PROVIDERS

POLL_SECONDS = 0.4  # between two reads of a stream, and between its checks for a stop or a disconnect
FALLBACK_SECONDS = 5  # a stream that nothing woke reads again after this
HEARTBEAT_SECONDS = 15
THREAD_UPLOAD = ["root", "thread-attachments"]
# The method behind each change, and the body fields that are its arguments: those it needs, then those it may have.
_CHANGES = {
    "messages": ("send", ("text", "idempotency_key"), ("expected_binding",)),
    "interrupt": ("interrupt", ("expected_binding",), ()),
    "answer": ("answer", ("expected_binding", "request_id", "decision"), ()),
    "close": ("close", (), ("expected_binding",)),
    "compact": ("session_commands.compact", (), ("expected_binding", "note")),
    "clear": ("session_commands.clear", ("idempotency_key",), ("expected_binding",)),
    "use-other-product": ("account_switch.use_other_product", (), ("client",)),
    "select": ("select", ("provider", "conversation_id", "expected_generation"), ()),
    "read": ("mark_read", ("sequence",), ()),
    "turn-on": ("turn_on", (), ()),
}
# What writes into a conversation: the Watcher's takes none of these from the owner. Settings needs its other routes.
_WRITES = frozenset({"messages", "attachments", "answer", "compact", "clear", "select"})


def _invalid(message):
    return DomainError("validation_error", message)


def _unregistered(what="Chat"):
    return DomainError("not_found", f"{what} endpoint is not registered")


def matches(parts):
    return parts == THREAD_UPLOAD or len(parts) >= 4 and (parts[0], parts[1], parts[3]) == ("root", "agents", "chat")


def _integer(request, name, default=None, *, minimum=0):
    raw = request.query_params.get(name)
    if raw is None:
        return default
    if not re.fullmatch(r"[0-9]{1,12}", raw) or int(raw) < minimum:
        raise _invalid(f"{name} must be a non-negative integer")
    return int(raw)


async def route(runtime, request, principal_id, parts, request_id):
    """``parts`` satisfies ``matches``, and the transport has authenticated the owner."""
    if request.headers.get("authorization") is not None:
        raise DomainError("forbidden", "Agent chat is for the owner's dashboard")
    chat, reads = runtime.native_chat, request.method == "GET"

    def run(call, *args, **options):
        call = partial(call, *args, **options)
        # A change is counted until its result is written, so that a stop waits for it.
        return run_sync(call if reads else partial(chat.session_work.during, "owner-request", call))

    if parts == THREAD_UPLOAD:
        if request.method != "POST":
            raise _unregistered("Attachment")
        data = await _upload(chat, request, run, chat.upload_thread, principal_id, await run(chat.thread_upload_target, principal_id))
    else:
        owned, tail = (principal_id, parts[2]), parts[4:]
        if not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", parts[2]):
            raise DomainError("not_found", "Select an active registered agent")
        if reads and tail == ["events"]:
            return await _events(chat, request, *owned, changes=getattr(runtime, "changes", None))
        if not reads and request.method != "POST":
            raise _unregistered()
        data = await (_read if reads else _change)(runtime, chat, request, run, owned, tail)
    result = response(OperationResult.ok(data, request_id=request_id))
    result.headers["Cache-Control"] = "private, no-store"
    return result


async def _read(runtime, chat, request, run, owned, tail):
    query = request.query_params
    match tail:
        case [] | ["history"]:
            before = _integer(request, "before")
            if tail and before is None:
                raise _invalid("before is required")
            limit = _integer(request, "limit", 50, minimum=1)
            conversation, provider = query.get("conversation"), query.get("provider")
            if conversation is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", conversation):
                raise _invalid("conversation must be a native conversation id")
            if provider is not None and provider not in PROVIDERS:
                raise _invalid("provider must be claude or codex")
            return await run(chat.history if tail else chat.state, *owned, before=before, limit=limit, conversation=conversation,
                             provider=provider)
        case ["attachment"] if mode.is_terminal(runtime.paths):
            return await run(chat.attachment_state, *owned)
        case ["commands"]:
            await run(chat.check_events, *owned)
            from qorqut.composition.locations import agent_workspace
            from qorqut.connectors import _probe_environment
            environment = _probe_environment()
            return await run(commands.catalog, query.get("client") or "", home=environment.get("HOME"),
                             claude_home=environment.get("CLAUDE_CONFIG_DIR"), workspace=agent_workspace(runtime.paths, owned[1]),
                             managed=not mode.is_terminal(runtime.paths))
        case ["options"]:
            return await run(launch_options.view, chat, runtime, *owned)
        case ["models"]:
            return await run(launch_options.models_view, chat, runtime, *owned)
    raise _unregistered()


async def _change(runtime, chat, request, run, owned, tail):
    from qorqut.sessions.view import require_not_session
    from qorqut.watcher.view import require_watcher_writable
    if getattr(chat, "database", None) is not None:
        await run(require_not_session, chat.database, owned[1])
        if len(tail) == 1 and tail[0] in _WRITES:
            await run(require_watcher_writable, chat.database, owned[1])
    if tail == ["attachments"]:
        return await _upload(chat, request, run, chat.upload, *owned, request.headers.get("x-chat-binding"))
    body = await read_json(request, limit=64 * 1024)
    name = tail[0] if len(tail) == 1 else None
    if name == "options":
        return await run(launch_options.change, chat, runtime, *owned, body)
    if name not in _CHANGES:
        raise _unregistered()
    method, needed, allowed = _CHANGES[name]
    sends = {"new_conversation"} if name == "messages" else set()
    checked_fields(body, {*needed, *allowed, *sends}, set(needed))
    if name == "use-other-product" and body.get("client", "claude") not in PROVIDERS:
        raise _invalid("client is claude or codex")
    return await run(attrgetter(method)(chat), *owned, *map(body.get, needed + allowed),
                     **{field: body.get(field, False) for field in sends})


async def _upload(chat, request, run, save, principal_id, agent_id, *binding):
    await run(chat.check_events, principal_id, agent_id)  # before any byte is read
    limit = uploads.MAX_BYTES
    check_body_length(request, limit)
    try:
        name = unquote_to_bytes(request.headers.get("x-file-name", "")).decode("utf-8")
    except UnicodeError:
        raise _invalid("The filename is invalid") from None
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise DomainError("payload_too_large", "Files must be 25 MB or smaller")
    return await run(save, principal_id, agent_id, request.headers.get("idempotency-key"), *binding, name, bytes(data))


async def _events(chat, request, principal_id, agent_id, *, changes=None):
    """Server-sent events from the ``Last-Event-ID`` or ``?cursor=`` on. Every read authorizes the owner again."""
    from qorqut.transport.http import STOPPING
    await run_sync(partial(chat.check_events, principal_id, agent_id))
    header = request.headers.get("last-event-id")
    cursor = int(header) if re.fullmatch(r"[0-9]{1,18}", header or "") else _integer(request, "cursor", 0)
    wakes = stream_wake.wakes_for(changes)

    async def stream():
        position, beat, limiter = cursor, time.monotonic(), anyio.CapacityLimiter(1)

        def read(**options):
            return run_sync(partial(chat.events, principal_id, agent_id, position, **options), limiter=limiter)
        wake = None if wakes is None else wakes.open(agent_id)  # here, so that the ``finally`` always closes it
        try:
            if position > (await read(limit=1))[1]:
                yield b"event: reset\ndata: {}\n\n"  # a restored database: the client has to reload
                position = 0
            while not STOPPING.is_set() and not await request.is_disconnected():
                if wake is not None:
                    wake.clear()
                events, _ = await read()
                read_at = time.monotonic()
                for event in events:
                    position = event["cursor"]
                    yield f"id: {position}\nevent: chat\ndata: {json.dumps(event, separators=(',', ':'))}\n\n".encode()
                    beat = time.monotonic()
                if len(events) >= 200:
                    continue
                if time.monotonic() - beat >= HEARTBEAT_SECONDS:
                    yield b": heartbeat\n\n"
                    beat = time.monotonic()
                if wake is None:
                    await anyio.sleep(POLL_SECONDS)
                elif not await _until_due(wake, request, STOPPING, read_at, beat):
                    break
        except DomainError:
            yield b"event: done\ndata: {}\n\n"
        finally:
            if wake is not None:
                wakes.close(wake)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def _until_due(wake, request, stopping, read_at, beat) -> bool:
    """False when the service stops or the client leaves before the next read, or the heartbeat, is due."""
    soonest, latest = read_at + POLL_SECONDS, min(read_at + FALLBACK_SECONDS, beat + HEARTBEAT_SECONDS)
    while (now := time.monotonic()) < latest and not (wake.is_set() and now >= soonest):
        if stopping.is_set() or await request.is_disconnected():
            return False
        if wake.is_set():
            await anyio.sleep(soonest - now)
        else:
            with anyio.move_on_after(min(latest - now, POLL_SECONDS)):
                await wake.wait()
    return True
