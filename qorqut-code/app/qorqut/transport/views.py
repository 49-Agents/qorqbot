"""The views of the change stream (``/root/events?views=``): each is the answer of its own read, sent whole once and then as what changed.

The read is made again, with all its checks, for every connection; an unchanged ETag makes that a 304, so the answer itself is built
once for all of them."""
import asyncio
from collections import deque
from datetime import date
from functools import partial
from itertools import zip_longest
import json
import logging
import time

from .call_timing import run_sync
from .differences import Answer

LOG = logging.getLogger(__name__)
LOOK_SECONDS = 0.25  # between the beginnings of two looks at a view
# The lists of each view whose items have an id of their own, and which field it is. The names are those of ``start.PARTS``.
KEYS = {"attention-queue": {"items": "id"}, "signoffs": {"items": "id"}, "reply-notifications": {"items": "id"},
        "reminders-due": {"schedules": "id"}}
# The kinds of change that can show in each.
KINDS = {"attention-queue": {"signoffs", "attention", "tasks", "tables", "agents", "jobs_routines", "schedules"},
         "signoffs": {"signoffs"}, "reply-notifications": {"attention", "signoffs", "tasks", "tables", "agents"},
         "reminders-due": {"jobs_routines", "schedules"}}
OF_THE_DAY = frozenset({"attention-queue"})  # the date is part of their ETag


def asked(names, tags):
    """The known views of a comma separated list, each once -> the tag of what the page holds, or ''."""
    names, found = names.split(","), {}
    for name, tag in zip_longest(names, tags.split(",")[:len(names)], fillvalue=""):
        if name in KEYS:
            found.setdefault(name, tag)
    return found


async def _compared(name, result):
    """The answer in a response of the view's read; None when it could not be made."""
    try:
        return await run_sync(lambda: Answer(json.loads(result.body)["data"], KEYS[name]))
    except Exception:
        LOG.exception("The view %s could not be compared", name)
        return None


async def tag(shared, name, result):
    """Of a successful response of the view's read: a stream that is opened with it sends only what changed since."""
    etag, answer = shared.latest(name) or (None, None)
    if etag is None or etag != result.headers.get("etag"):
        answer = await _compared(name, result)
    return answer and answer.sent.tag


class Views:
    """Of one connection, on its loop. ``look(name, etag)`` answers like the view's route and never raises; ``wake`` is called when
    ``ready`` has something to send."""

    def __init__(self, wanted, shared, look, wake):
        self._shared, self._look, self._wake = shared, look, wake
        self._one = asyncio.Lock()  # one view after the other: builds at the same time only cost each other time
        self._stale, self._day, self._ready = {name: asyncio.Event() for name in wanted}, date.today(), deque()
        self._tasks = [asyncio.create_task(self._follow(name, tag)) for name, tag in wanted.items()]

    def close(self):
        for task in self._tasks:
            task.cancel()

    def changed(self, kinds):
        for name, stale in self._stale.items():
            if "*" in kinds or not KINDS[name].isdisjoint(kinds):
                stale.set()

    def ready(self):
        """The messages to send now: of each view at most one waits here."""
        if self._day != date.today():
            self._day = date.today()
            for name in self._stale.keys() & OF_THE_DAY:
                self._stale[name].set()
        while self._ready:
            message, taken = self._ready.popleft()
            taken.set()
            yield b"event: view\ndata: " + message + b"\n\n"

    async def _send(self, message):
        taken = asyncio.Event()
        self._ready.append((message, taken))
        self._wake()
        await taken.wait()

    async def _follow(self, name, tag):
        """``tag`` is that of what the page holds; ``sent`` is what this connection sent, or found there."""
        held, stale, sent, keys = self._shared.open(name), self._stale[name], None, {"keys": KEYS[name]}
        try:
            while True:
                stale.clear()
                begun, message = time.monotonic(), None
                async with self._one:
                    answer = await self._answer(name, held)
                if answer is None:
                    sent, tag, message = None, "", json.dumps({"view": name, "void": True}, separators=(",", ":")).encode()
                else:
                    if answer.sent.tag != (tag if sent is None else sent.tag):
                        message, keys = await run_sync(partial(answer.since, sent, view=name, **keys)), {}
                    sent = answer.sent
                answer = None  # only its hashes are kept while the view waits
                if message is not None:
                    await self._send(message)
                message = None
                await stale.wait()
                await asyncio.sleep(max(0, begun + LOOK_SECONDS - time.monotonic()))
        finally:
            self._shared.close(held)

    async def _answer(self, name, held):
        """None when the read failed or was refused."""
        async with held.lock:
            etag, answer = held.answer or (None, None)
            result = await self._look(name, etag)
            if result.status_code == 304:
                return answer
            if result.status_code != 200:
                return None
            answer = await _compared(name, result)
            if answer is None:
                return None
            held.answer = result.headers.get("etag"), answer
            return answer
