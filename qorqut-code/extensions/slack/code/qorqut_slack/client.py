"""Every request this extension makes to Slack, and every assumption about Slack's answers.

Slack answers HTTP 200 with ``{"ok": false, "error": "<code>"}`` for most refusals; this module turns those, rate limits
and network failures into ``DomainError`` and turns the payloads into small normalized dicts. No raw Slack payload leaves
this module, so a correction to a Slack shape is a change here only.

Error mapping: ``invalid_auth``, ``token_revoked``, ``account_inactive``, ``not_authed`` -> ``slack_reconnect_required``;
``missing_scope`` -> ``slack_missing_scope``; HTTP 429 or ``ratelimited`` -> ``slack_rate_limited`` (retryable, ``details``
``{"retry_after": seconds}``); ``channel_not_found``, ``not_in_channel``, ``user_not_found`` -> ``not_found``; network
failure or HTTP 5xx -> ``operation_unavailable`` (retryable); any other Slack refusal -> ``slack_error`` carrying only
Slack's short error word. No error text contains a token, a message text or a recipient. Redirects are never followed, so a
token cannot be sent to another address."""

from __future__ import annotations

import re

import httpx

from qorqut_operations.contracts import DomainError

BASE = "https://slack.com/api/"
RECONNECT = {"invalid_auth", "token_revoked", "account_inactive", "not_authed"}
NOT_FOUND = {"channel_not_found", "not_in_channel", "user_not_found"}
CHANNEL_ID = re.compile(r"^[CDG][A-Z0-9]{2,20}$")
MAX_TEXT = 4000   # Slack's recommended message limit
WORD = re.compile(r"^[a-z0-9_]{1,64}$")
RESPONSE_LIMIT = 8 * 1024 * 1024


def validate_payload(channel_id, text) -> None:
    """Refuse a conversation id that is not ``^[CDG][A-Z0-9]{2,20}$`` or a text that is not a string of 1 to 4000
    characters. Raises ``validation_error`` with fixed messages that never quote the value."""
    if not isinstance(channel_id, str) or CHANNEL_ID.fullmatch(channel_id) is None:
        raise DomainError("validation_error", "Use a conversation id from slack_conversations",
                          field_errors={"conversation_id": "Not a Slack conversation id"})
    if not isinstance(text, str) or not 1 <= len(text) <= MAX_TEXT:
        raise DomainError("validation_error", "Message text must be 1 to 4000 characters",
                          field_errors={"text": "Must be 1 to 4000 characters"})


def _retry_after(response) -> int:
    try:
        return max(1, min(int(response.headers.get("Retry-After", "")), 3600))
    except ValueError:
        return 5


def _rate_limited(seconds):
    return DomainError("slack_rate_limited", "Slack is rate limiting requests. Try again shortly.", retryable=True,
                       details={"retry_after": seconds})


def _call(method, token, params, transport, timeout):
    """One Web API call; returns Slack's parsed ``ok`` object. Only this function talks to the network."""
    params = {key: value for key, value in params.items() if value is not None}
    try:
        with httpx.Client(timeout=timeout, transport=transport, follow_redirects=False) as http:
            response = http.post(BASE + method, data=params, headers={"Authorization": "Bearer " + token})
    except httpx.HTTPError:
        raise DomainError("operation_unavailable", "Slack could not be reached. Try again in a moment.", retryable=True) from None
    if response.status_code == 429:
        raise _rate_limited(_retry_after(response))
    if response.status_code >= 500:
        raise DomainError("operation_unavailable", "Slack is unavailable. Try again in a moment.", retryable=True)
    try:
        body = response.json() if len(response.content) <= RESPONSE_LIMIT else None
    except ValueError:
        body = None
    if response.status_code != 200 or not isinstance(body, dict):
        raise DomainError("slack_error", f"Slack answered HTTP {response.status_code} with an unreadable reply")
    if body.get("ok") is True:
        return body
    word = body.get("error")
    word = word if isinstance(word, str) and WORD.fullmatch(word) else "unknown"
    if word in RECONNECT:
        raise DomainError("slack_reconnect_required", "Slack no longer accepts the saved keys. Connect Slack again.")
    if word == "missing_scope":
        raise DomainError("slack_missing_scope", "The Slack app lacks a permission this needs. Recreate it from the manifest.")
    if word == "ratelimited":
        raise _rate_limited(_retry_after(response))
    if word in NOT_FOUND:
        raise DomainError("not_found", "Slack could not find that conversation or person")
    raise DomainError("slack_error", f"Slack refused the request ({word})")


def _kind(item) -> str:
    if item.get("is_im"):
        return "im"
    if item.get("is_mpim"):
        return "mpim"
    if item.get("is_private") or item.get("is_group"):
        return "group"
    return "channel"


def _conversation(item) -> dict:
    return {"id": item.get("id"), "name": item.get("name") or None, "kind": _kind(item),
            "is_member": bool(item.get("is_member", item.get("is_im", False) or item.get("is_mpim", False))),
            "user_id": item.get("user") if item.get("is_im") else None}


def _message(item) -> dict:
    return {"ts": item.get("ts"), "user_id": item.get("user"), "text": item.get("text") or "",
            "thread_ts": item.get("thread_ts"), "reply_count": int(item.get("reply_count") or 0),
            "bot": bool(item.get("bot_id")) or item.get("subtype") == "bot_message", "subtype": item.get("subtype")}


class Slack:
    """The Web API as the owner (user token). Each method returns a normalized dict:

    ``auth_test()`` -> ``{team_id, team_name, user_id, user_name}``
    ``conversations(types, cursor, limit)`` -> ``{conversations: [{id, name | None, kind, is_member, user_id | None}],
    next_cursor | None}``; ``kind`` is ``im``, ``mpim``, ``channel`` or ``group``; ``types`` is Slack's comma list
    (``public_channel,private_channel,mpim,im``); ``user_id`` is the other person of an ``im``.
    ``info(channel_id)`` -> one conversation dict as above.
    ``history(channel_id, ...)`` -> ``{messages: [{ts, user_id | None, text, thread_ts | None, reply_count, bot, subtype}],
    has_more}`` oldest first; with ``thread_ts`` it reads that thread (parent first).
    ``search(query, count, page)`` -> ``{matches: [{conversation_id, conversation_name | None, user_id | None,
    username | None, ts, text, permalink}], total, page, pages}``
    ``user(user_id)`` -> ``{id, name, bot}`` where ``name`` is the display name, else real name, else handle.
    ``open_dm(user_id)`` -> ``{conversation_id}`` (opens a conversation; sends nothing).
    ``post(channel_id, text, thread_ts)`` -> ``{conversation_id, ts}``
    ``revoke()`` -> ``{revoked: bool}``"""

    def __init__(self, user_token, *, transport=None, timeout=20):
        self._token, self._transport, self._timeout = user_token, transport, timeout

    def _call(self, method, **params):
        return _call(method, self._token, params, self._transport, self._timeout)

    def auth_test(self):
        body = self._call("auth.test")
        return {"team_id": body.get("team_id"), "team_name": body.get("team"), "user_id": body.get("user_id"),
                "user_name": body.get("user")}

    def conversations(self, types, cursor=None, limit=200):
        body = self._call("conversations.list", types=types, cursor=cursor or None, limit=limit, exclude_archived="true")
        return {"conversations": [_conversation(item) for item in body.get("channels") or []],
                "next_cursor": (body.get("response_metadata") or {}).get("next_cursor") or None}

    def info(self, channel_id):
        return _conversation(self._call("conversations.info", channel=channel_id).get("channel") or {})

    def history(self, channel_id, *, limit, oldest=None, latest=None, thread_ts=None):
        if thread_ts:
            body = self._call("conversations.replies", channel=channel_id, ts=thread_ts, limit=limit, oldest=oldest,
                              latest=latest)
        else:
            body = self._call("conversations.history", channel=channel_id, limit=limit, oldest=oldest, latest=latest)
        messages = sorted((_message(item) for item in body.get("messages") or []), key=lambda m: float(m["ts"] or 0))
        return {"messages": messages, "has_more": bool(body.get("has_more"))}

    def search(self, query, *, count, page=1):
        body = self._call("search.messages", query=query, count=count, page=page).get("messages") or {}
        paging = body.get("paging") or {}
        matches = [{"conversation_id": (item.get("channel") or {}).get("id"),
                    "conversation_name": (item.get("channel") or {}).get("name"), "user_id": item.get("user"),
                    "username": item.get("username"), "ts": item.get("ts"), "text": item.get("text") or "",
                    "permalink": item.get("permalink")} for item in body.get("matches") or []]
        return {"matches": matches, "total": int(paging.get("total") or body.get("total") or 0),
                "page": int(paging.get("page") or page), "pages": int(paging.get("pages") or 1)}

    def user(self, user_id):
        item = self._call("users.info", user=user_id).get("user") or {}
        profile = item.get("profile") or {}
        name = profile.get("display_name") or profile.get("real_name") or item.get("real_name") or item.get("name") or user_id
        return {"id": item.get("id") or user_id, "name": name, "bot": bool(item.get("is_bot"))}

    def open_dm(self, user_id):
        return {"conversation_id": (self._call("conversations.open", users=user_id).get("channel") or {}).get("id")}

    def post(self, channel_id, text, thread_ts=None):
        validate_payload(channel_id, text)
        body = self._call("chat.postMessage", channel=channel_id, text=text, thread_ts=thread_ts)
        return {"conversation_id": body.get("channel") or channel_id, "ts": body.get("ts")}

    def revoke(self):
        return {"revoked": bool(self._call("auth.revoke").get("revoked"))}


def open_socket_url(app_token, *, transport=None) -> str:
    """The ``wss://`` address for one Socket Mode connection (``apps.connections.open``, app-level token). Each address
    is single-use, so a reconnect asks again."""
    url = _call("apps.connections.open", app_token, {}, transport, 20).get("url")
    if not isinstance(url, str) or not url.startswith("wss://"):
        raise DomainError("slack_error", "Slack gave no usable connection address")
    return url
