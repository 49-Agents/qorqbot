"""Host client of the personal WhatsApp connector's read interface.

The connector answers four read-only requests on its own private Unix socket, the read socket of the binding: GET
``/status``, ``/chats``, ``/messages`` and ``/changes``. This client sends exactly those, with the checks the connector's own
read tool made before it asked, and returns the connector's JSON answer unchanged. It holds no approval or access logic: the
host operation ``whatsapp_read`` (``operations.py``) decides who may read, and the connector decides what the index holds.

Nothing here reads the session keys, marks a chat read or sends. A request that fails says one fixed sentence and never
quotes the query.
"""

from __future__ import annotations

import base64
from datetime import datetime
import http.client
import json
from urllib.parse import urlencode

from qorqut_operations.contracts import DomainError
from qorqut_system import channel

ACTIONS = ("status", "chats", "messages", "changes")
RESPONSE_LIMIT = 16 << 20
TIMEOUT = 15.0
DEFAULT_LIMIT = 50
BOUNDS = "invalid query or page bounds"
UNAVAILABLE = "personal WhatsApp reader is unavailable; check the connector service"
FAILED = "personal WhatsApp read failed; check arguments and connector status"
INVALID = "invalid connector response"


def check_arguments(args: dict) -> dict:
    """The request the connector's own read tool would have sent: the arguments with their defaults, or a refusal.

    The rules are the connector's (``native/api.go``): an action of the four, a page size of 1 to 100 (50 when not given),
    a cursor of 0 or more, bounded text, and for ``messages`` a chat or a query. A ``before`` cursor must be the connector's
    own page key. ``since`` belongs to ``chats`` only: Unix seconds or an ISO-8601 time with a UTC offset, sent as the
    normalized number of seconds."""
    action = args.get("action")
    if action not in ACTIONS:
        raise DomainError("validation_error", "invalid action")
    chat_id, query = args.get("chat_id", ""), args.get("query", "")
    before, after_chat = args.get("before", ""), args.get("after_chat", "")
    after, limit = args.get("after", 0), args.get("limit") or DEFAULT_LIMIT
    since = args.get("since")
    texts = (chat_id, query, before, after_chat)
    if (not all(isinstance(value, str) for value in texts) or type(after) is not int or type(limit) is not int
            or not 1 <= limit <= 100 or after < 0 or len(query) > 256 or len(chat_id) > 256 or len(before) > 1024
            or len(after_chat) > 1024):
        raise DomainError("validation_error", BOUNDS)
    if action == "messages" and not chat_id and not query:
        raise DomainError("validation_error", "messages requires chat_id or query")
    if before and not _page_key(before):
        raise DomainError("validation_error", "invalid before cursor")
    request = {"action": action, "chat_id": chat_id, "query": query, "before": before, "after_chat": after_chat,
               "after": after, "limit": limit}
    if since is not None:
        if action != "chats":
            raise DomainError("validation_error", BOUNDS)
        request["since"] = _since_seconds(since)
    return request


def _since_seconds(value) -> int:
    """A ``chats`` bound as Unix seconds: an integer of 0 or more, or an ISO-8601 time that carries a UTC offset.

    A naive time, a date alone, a bool, a float or a time before 1970 is refused with the one fixed bounds sentence."""
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
            if moment.tzinfo is not None:
                seconds = int(moment.timestamp())
                if seconds >= 0:
                    return seconds
        except (ValueError, OSError, OverflowError):
            pass
    raise DomainError("validation_error", BOUNDS)


def _page_key(cursor: str) -> bool:
    """Whether ``cursor`` is a page key the connector made: URL-safe base64 of an object that names a chat and a message
    (the connector reads the names without regard to case)."""
    if "=" in cursor:
        return False        # the connector's cursors are unpadded
    try:
        body = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        key = json.loads(body)
    except ValueError:
        return False
    if not isinstance(key, dict):
        return False
    named = {name.lower(): value for name, value in key.items() if isinstance(name, str)}
    return all(isinstance(named.get(name), str) and named[name] for name in ("id", "chat"))


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("whatsapp.local", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = channel.new_socket()
        channel.connect_socket(self.sock, self._path, timeout=self.timeout)


class ReadClient:
    """One connector's read socket (``socket`` is the binding's)."""

    def __init__(self, path):
        self.socket = path

    def read(self, args: dict) -> dict:
        """The connector's answer to one read request (see ``check_arguments``), as the object it sent."""
        request = check_arguments(args)
        action = request.pop("action")
        target = "/" + action + "?" + urlencode(request)
        connection = _UnixConnection(self.socket, TIMEOUT)
        try:
            try:
                connection.connect()
                connection.request("GET", target)
                reply = connection.getresponse()
                data = reply.read(RESPONSE_LIMIT + 1)
            except (OSError, http.client.HTTPException):
                raise DomainError("operation_unavailable", UNAVAILABLE) from None
            status = reply.status
        finally:
            connection.close()
        if status != 200:
            raise DomainError("operation_failed", FAILED)
        try:
            value = json.loads(data) if len(data) <= RESPONSE_LIMIT else None
        except ValueError:
            value = None
        if not isinstance(value, dict):
            raise DomainError("external_result_invalid", INVALID)
        return value
