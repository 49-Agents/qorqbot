"""What the dashboard reads when it opens, answered in one stream: a JSON line for each part, sent the moment it is ready."""
import json

import anyio
from starlette.requests import Request
from starlette.responses import StreamingResponse

AT_ONCE = 4  # parts worked on at the same time
CHAT = "/root/agents/{agent}/chat"
# The read that each part stands for, as the dashboard names it; the due reminders are an operation and have none.
PARTS = {
    "session": "/session", "project": "/project", "testing-mode": "/root/testing-mode", "agents": "/root/agents",
    "runtime": "/root/agents/runtime", "display-preferences": "/root/display-preferences", "chat": CHAT + "?limit=30",
    "chat-options": CHAT + "/options", "chat-models": CHAT + "/models", "attention-queue": "/root/attention-queue",
    "signoffs": "/root/signoffs?states=pending&limit=50", "reply-notifications": "/root/reply-notifications",
    "sessions": "/root/sessions?state=active", "extensions": "/root/extensions", "account": "/root/account",
    "onboarding": "/root/onboarding", "connector-status": "/root/connectors?fields=status", "reminders-due": None}
OF_AGENT = frozenset(name for name, path in PARTS.items() if path and path.startswith(CHAT))


def asked(names):
    """The known parts of a comma separated list, each once, in its order."""
    return [name for name in dict.fromkeys(names.split(",")) if name in PARTS]


def part_request(request, path, etag=None):
    """The request ``path`` would have been: everything of the caller stays, but the tag, which is of another read."""
    path, _, query = path.partition("?")
    headers = [(name, value) for name, value in request.scope["headers"] if name != b"if-none-match"]
    if etag is not None:
        headers.append((b"if-none-match", etag.encode()))
    return Request({**request.scope, "path": "/api" + path, "raw_path": ("/api" + path).encode(), "query_string": query.encode(),
                    "path_params": {"path": path[1:]}, "headers": headers})


class Parts(StreamingResponse):
    """``answer(name)`` gives the path, the response and the change stream's tag (or None) of one part and never raises; ``goes_on()`` says whether somebody
    still listens. No thread is held between the parts. ``position``, of the change feed before any part was read, goes first."""

    media_type = "application/x-ndjson"

    def __init__(self, names, answer, goes_on, position=None):
        super().__init__(iter(()), headers={"X-Accel-Buffering": "no"})
        self.names, self.answer, self.goes_on, self.position = names, answer, goes_on, position
        self.finished = lambda sent: None  # called with the number of bytes when the stream ends, however it ends

    async def stream_response(self, send):
        waiting, sending, sent = list(reversed(self.names)), anyio.Lock(), 0

        async def write(line, more=True):
            nonlocal sent
            async with sending:
                await send({"type": "http.response.body", "body": line, "more_body": more})
                sent += len(line)

        async def work():
            while waiting and await self.goes_on():
                if waiting:  # another worker may have taken the last one meanwhile
                    name = waiting.pop()
                    await write(self.line(name, *await self.answer(name)))
        try:
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            if self.position is not None:
                await write(json.dumps({"part": "position", "body": self.position}, separators=(",", ":")).encode() + b"\n")
            async with anyio.create_task_group() as group:
                for _ in range(AT_ONCE):
                    group.start_soon(work)
            # A stream that was cut short does not claim its end.
            await write(b"" if waiting else b'{"end":true}\n', more=False)
        finally:
            self.finished(sent)

    @staticmethod
    def line(name, path, result, tag=None):
        head = {"part": name, "path": path, "status": result.status_code, "etag": result.headers.get("etag")}
        head = json.dumps(head if tag is None else {**head, "tag": tag}, separators=(",", ":"))
        return head[:-1].encode() + b',"body":' + (result.body or b"null") + b"}\n"
