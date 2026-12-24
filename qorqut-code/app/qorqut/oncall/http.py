"""On-call's owner-only HTTP surface: ``/api/root/oncall``, written down in ``HTTP.md`` beside this module.

The shared transport hands every request under that prefix here (``transport/http.py``) after the dashboard's owner
identity and the Host/Origin checks; any ``Authorization`` header is refused, so no agent, On-call itself included, reaches
these routes. Nothing here is a registered operation, so MCP never reaches it either.

A call adds ``speech`` (the voice, streamed as it is made), ``alive``, ``hold``, ``times`` and, on its page's event
stream, the replies while they are written.

``start``/``stop`` run the runtime's service thread with the other service threads (``service/runtime.py``); stopping the
service ends the session. Start and a message are counted as session work (``native_chat/session_work.py``), so the
service's stop waits for them; Stop and interrupt are never refused.
"""

from __future__ import annotations

import json
import logging
import re
import time
from contextlib import asynccontextmanager
from functools import partial

import anyio
from starlette.responses import StreamingResponse

from qorqut.native_chat.session_work import SessionWork
from qorqut.transport.http import checked_fields, read_json
from qorqut.transport.results import failure, response
from qorqut_operations.contracts import DomainError, OperationResult

MAX_BODY = 4 * 1024
MAX_MESSAGE_BODY = 128 * 1024               # 20,000 characters, each up to six bytes once escaped
MAX_SPEECH_BODY = 16 * 1024
SPEECH_CHARACTERS = 1000
SAMPLE_RATE = 24_000                        # of the voice's sound: signed 16-bit little-endian, mono
VOICE_LOAD_SECONDS = 60.0                   # how long ``speech`` waits for a voice that is still loading
HEARTBEAT_SECONDS = 15.0
POLL_SECONDS = 0.2
ABANDON_POLL_SECONDS = 0.03
SLOW_SECONDS = 1.0                          # a sentence's first byte later than this goes to the service's log
WORDS_POLL_SECONDS = 0.015                  # on the call's page: words go on as soon as they are read
TIMES = ("transcribed_ms", "words_ms", "sound_ms", "cut_ms")
STATUSES = {"already_active": 409, "voice_unavailable": 503}
LOG = logging.getLogger(__name__)


class OnCallHttp:
    def __init__(self, *, runtime, session_work=None):
        self.runtime = runtime
        self.session_work = session_work or SessionWork()

    # ----- the service thread ----------------------------------------------------------------------------------------

    def start(self):
        self.runtime.start_service()

    def stop(self, timeout=5):
        self.runtime.stop_service(timeout)

    @property
    def thread(self):
        return self.runtime.thread

    # ----- one request -----------------------------------------------------------------------------------------------

    async def route(self, request, tail, request_id):
        """Answer one request; ``tail`` is the path after ``/api/root/oncall``, already split."""
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "On-call is for the owner's dashboard")
        run = anyio.to_thread.run_sync
        if request.method == "GET":
            if not tail:
                return self._answer(await run(self.runtime.state), request_id)
            if tail == ["history"]:
                return self._answer(await run(partial(self.runtime.history, _integer(request, "before"),
                                                      _integer(request, "limit"))), request_id)
            if tail == ["events"]:
                return self._events(request)
        if request.method == "POST":
            if tail == ["start"]:
                return await self._start(request, request_id)
            if tail == ["stop"]:
                checked_fields(await read_json(request, limit=MAX_BODY), set())
                await run(self.runtime.stop)
                return self._answer(await run(self.runtime.state), request_id)
            if tail == ["messages"]:
                return await self._message(request, request_id)
            if tail == ["interrupt"]:
                body = await read_json(request, limit=MAX_BODY)
                checked_fields(body, {"spare_acts"})
                spare = _flag(body, "spare_acts")
                return self._answer({"stopped": await run(partial(self.runtime.interrupt, spare_acts=spare))},
                                    request_id)
            if tail == ["speech"]:
                return await self._speech(request, request_id)
            if tail == ["alive"]:
                body = await read_json(request, limit=MAX_BODY)
                checked_fields(body, {"session"}, {"session"})
                await run(self.runtime.alive, _session(body))
                return self._answer({}, request_id)
            if tail == ["hold"]:
                body = await read_json(request, limit=MAX_BODY)
                checked_fields(body, {"held", "speaking"}, {"held"})
                if body["held"] is None:
                    raise DomainError("validation_error", "held must be true or false", field_errors={"held": "boolean"})
                held, speaking = _flag(body, "held"), _flag(body, "speaking")
                return self._answer({"held": await run(self.runtime.hold, held, speaking)}, request_id)
            if tail == ["times"]:
                return await self._times(request, request_id)
        raise DomainError("not_found", "On-call endpoint is not registered")

    async def _start(self, request, request_id):
        body = await read_json(request, limit=MAX_BODY)
        checked_fields(body, {"model", "effort", "call"})
        for name in ("model", "effort"):
            if body.get(name) is not None and not isinstance(body[name], str):
                raise DomainError("validation_error", f"{name} must be text", field_errors={name: "text"})
        call = _flag(body, "call")
        try:
            await self._change(partial(self.runtime.start, model=body.get("model"), effort=body.get("effort"), call=call))
        except DomainError as error:
            return failure(error, request_id, statuses=STATUSES)
        return self._answer(await anyio.to_thread.run_sync(self.runtime.state), request_id)

    async def _message(self, request, request_id):
        body = await read_json(request, limit=MAX_MESSAGE_BODY)
        checked_fields(body, {"text", "idempotency_key", "heard", "unclear"}, {"text", "idempotency_key"})
        key, created = await self._change(partial(self.runtime.send, body["text"], body["idempotency_key"],
                                                  heard=body.get("heard"), unclear=_flag(body, "unclear")))
        state = await anyio.to_thread.run_sync(self.runtime.state)
        return self._answer({**state, "message_key": key, "created": created}, request_id)

    async def _change(self, call):
        return await anyio.to_thread.run_sync(partial(self.session_work.during, "oncall-request", call))

    async def _speech(self, request, request_id):
        """One text in the call's voice, streamed as it is made. Closing the request stops the work."""
        body = await read_json(request, limit=MAX_SPEECH_BODY)
        checked_fields(body, {"session", "text"}, {"session", "text"})
        session, said = _session(body), body["text"]
        if not isinstance(said, str) or not said.strip() or len(said) > SPEECH_CHARACTERS:
            raise DomainError("validation_error", f"text is 1 to {SPEECH_CHARACTERS} characters",
                              field_errors={"text": "1 to 1000 characters"})
        sound, asked = None, time.monotonic()
        try:
            voice = await self._ready_voice(request, session)
            there = time.monotonic()
            sound = _Sound(voice.say(said))
            piece = await _first_piece(request, sound)            # a voice that cannot say it answers an error
            if time.monotonic() - asked > SLOW_SECONDS:
                LOG.warning("On-call speech: first byte after %d ms, %d of them waiting for the voice to be there",
                            (time.monotonic() - asked) * 1000, (there - asked) * 1000)
        except Exception as error:  # noqa: BLE001 - whatever the voice raised, the call goes on in text
            if sound is not None:
                await anyio.to_thread.run_sync(sound.close)
            if not isinstance(error, DomainError):
                LOG.warning("On-call's voice could not speak: %s", type(error).__name__)
                error = DomainError("voice_unavailable", "The voice could not speak", retryable=True)
            return failure(error, request_id, statuses=STATUSES)
        return _Stream(_pieces(sound, piece), _closing(sound), media_type="audio/pcm",
                       headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no",
                                "X-Sample-Rate": str(SAMPLE_RATE)})

    async def _ready_voice(self, request, session):
        """The voice once it has loaded."""
        from qorqut.transport.http import STOPPING

        deadline = time.monotonic() + VOICE_LOAD_SECONDS
        while True:
            voice = await anyio.to_thread.run_sync(self.runtime.voice_for, session)
            if voice is not None:
                return voice
            if STOPPING.is_set() or time.monotonic() >= deadline or await request.is_disconnected():
                raise DomainError("voice_unavailable", "The voice is still loading", retryable=True)
            await anyio.sleep(POLL_SECONDS)

    async def _times(self, request, request_id):
        body = await read_json(request, limit=MAX_BODY)
        checked_fields(body, set(TIMES))
        for name in TIMES:
            value = body.get(name)
            if value is not None and (type(value) is not int or not 0 <= value < 10**9):
                raise DomainError("validation_error", f"{name} is a whole number of milliseconds or null",
                                  field_errors={name: "whole number"})
        await anyio.to_thread.run_sync(self.runtime.times, {name: body.get(name) for name in TIMES})
        return self._answer({}, request_id)

    def _events(self, request):
        """Server-sent events: ``changed`` when the stream opens and whenever something the screen shows changed; the page
        then reads ``GET /api/root/oncall``. It stays open while On-call is off. A heartbeat says it is alive.

        With ``?call=<session id>`` it is the stream of that call's page, which also gets ``words``."""
        from qorqut.transport.http import STOPPING   # set when the service is asked to stop; the stream then ends

        call = request.query_params.get("call")

        async def stream():
            seen, beat, looked, number = None, time.monotonic(), 0.0, None
            while not STOPPING.is_set() and not await request.is_disconnected():
                now = time.monotonic()
                if not call or now - looked >= POLL_SECONDS:
                    looked = now
                    revision, found = await anyio.to_thread.run_sync(self.runtime.signal)
                    if revision != seen:
                        seen, beat = revision, now
                        yield _event("changed", found)
                    elif now - beat >= HEARTBEAT_SECONDS:
                        beat = now
                        yield b": heartbeat\n\n"
                if call:
                    number, replies = self.runtime.words(call, number)
                    for reply in replies:
                        yield _event("words", reply)
                await anyio.sleep(WORDS_POLL_SECONDS if call else POLL_SECONDS)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    def _answer(self, data, request_id):
        result = response(OperationResult.ok(data, request_id=request_id))
        result.headers["Cache-Control"] = "private, no-store"
        return result


class _Stream(StreamingResponse):
    """A streamed answer inside ``around``, which is left however the answer ends, the client going away included."""

    def __init__(self, content, around, **options):
        super().__init__(content, **options)
        self.around = around

    async def __call__(self, scope, receive, send):
        async with self.around:
            await super().__call__(scope, receive, send)


class _Sound:
    """The voice saying one text: ``next`` gives its pieces, then None; ``close`` ends the work, once."""

    def __init__(self, saying):
        self.saying, self.pieces = saying, None

    def next(self):
        if self.pieces is None:
            self.pieces = iter(self.saying.__enter__())
        return next(self.pieces, None)

    def close(self):
        saying, self.saying = self.saying, None
        if saying is not None and self.pieces is not None:
            saying.__exit__(None, None, None)


async def _first_piece(request, sound):
    """The first piece of ``sound``. It can be a while coming, the voice taking one sentence at a time: a caller that
    leaves meanwhile ends the work then, not when the piece arrives."""
    outcome = []

    async def make():
        try:
            outcome.append((await anyio.to_thread.run_sync(sound.next), None))
        except Exception as error:  # noqa: BLE001 - raised again below, outside the task group
            outcome.append((None, error))

    async with anyio.create_task_group() as group:
        group.start_soon(make)
        while not outcome:
            if sound.pieces is not None and await request.is_disconnected():
                await anyio.to_thread.run_sync(sound.close)
            await anyio.sleep(ABANDON_POLL_SECONDS)
    piece, error = outcome[0]
    if error is not None:
        raise error
    return piece


@asynccontextmanager
async def _closing(sound):
    try:
        yield
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(sound.close)


async def _pieces(sound, piece):
    while piece is not None:
        yield piece
        try:
            piece = await anyio.to_thread.run_sync(sound.next)
        except Exception as error:  # noqa: BLE001 - whatever the voice raised; the state says why
            # Raised on: the answer then breaks off instead of ending, and a sentence cut short does not pass for one said.
            LOG.warning("On-call's voice stopped while speaking: %s", type(error).__name__)
            raise


def _event(name, data) -> bytes:
    return f"event: {name}\ndata: ".encode() + json.dumps(data, separators=(",", ":")).encode() + b"\n\n"


def _session(body) -> str:
    if not isinstance(body["session"], str):
        raise DomainError("validation_error", "session must be text", field_errors={"session": "text"})
    return body["session"]


def _flag(body, name) -> bool:
    value = body.get(name)
    if value is not None and not isinstance(value, bool):
        raise DomainError("validation_error", f"{name} must be true or false", field_errors={name: "boolean"})
    return bool(value)


def _integer(request, name):
    raw = request.query_params.get(name)
    if raw is None:
        return None
    if not re.fullmatch(r"[0-9]{1,12}", raw):
        raise DomainError("validation_error", f"{name} must be a non-negative integer")
    return int(raw)
