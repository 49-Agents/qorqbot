from __future__ import annotations

import re

import httpx

from qorqut_operations.contracts import DomainError

BASE = "https://slack.com/api/"
MAX_TEXT = 4000
RESPONSE_LIMIT = 8 * 1024 * 1024
CHANNEL_ID = re.compile(r"^[CDG][A-Z0-9]{2,20}$")
# Slack's error word -> (code, message) of the DomainError.
_REFUSALS = {
    **dict.fromkeys(("invalid_auth", "token_revoked", "account_inactive", "not_authed"),
                    ("slack_reconnect_required", "Slack no longer accepts the saved keys. Connect Slack again.")),
    **dict.fromkeys(("channel_not_found", "not_in_channel", "user_not_found"),
                    ("not_found", "Slack could not find that conversation or person")),
    "missing_scope": ("slack_missing_scope", "The Slack app lacks a permission this needs. Recreate it from the manifest."),
}


def invalid(message, field, detail=None) -> DomainError:
    return DomainError("validation_error", message, field_errors={field: detail or message})


def validate_payload(channel_id, text) -> None:
    if not isinstance(channel_id, str) or not CHANNEL_ID.fullmatch(channel_id):
        raise invalid("Use a conversation id from slack_conversations", "conversation_id", "Not a Slack conversation id")
    if not isinstance(text, str) or not 1 <= len(text) <= MAX_TEXT:
        raise invalid("Message text must be 1 to 4000 characters", "text", "Must be 1 to 4000 characters")


def _unavailable(message):
    return DomainError("operation_unavailable", message, retryable=True)


def _request(method, token, params, transport, timeout=20) -> dict:
    try:
        with httpx.Client(timeout=timeout, transport=transport, follow_redirects=False) as http:
            response = http.post(BASE + method, headers={"Authorization": "Bearer " + token},
                                 data={key: value for key, value in params.items() if value is not None})
    except httpx.HTTPError:
        raise _unavailable("Slack could not be reached. Try again in a moment.") from None
    status, word = response.status_code, "ratelimited"
    if status >= 500:
        raise _unavailable("Slack is unavailable. Try again in a moment.")
    if status != 429:
        try:
            body = response.json() if len(response.content) <= RESPONSE_LIMIT else None
        except ValueError:
            body = None
        if status != 200 or not isinstance(body, dict):
            raise DomainError("slack_error", f"Slack answered HTTP {status} with an unreadable reply")
        if body.get("ok") is True:
            return body
        word = body.get("error")
        word = word if isinstance(word, str) and re.fullmatch("[a-z0-9_]{1,64}", word) else "unknown"
    if word == "ratelimited":
        try:
            seconds = max(1, min(int(response.headers.get("Retry-After", "")), 3600))
        except ValueError:
            seconds = 5
        raise DomainError("slack_rate_limited", "Slack is rate limiting requests. Try again shortly.", retryable=True,
                          details={"retry_after": seconds})
    raise DomainError(*_REFUSALS.get(word, ("slack_error", f"Slack refused the request ({word})")))


def from_bot(item) -> bool:
    return bool(item.get("bot_id")) or item.get("subtype") == "bot_message"


def _conversation(item) -> dict:
    im, mpim = item.get("is_im"), item.get("is_mpim")
    private = item.get("is_private") or item.get("is_group")
    return {"id": item.get("id"), "name": item.get("name") or None,
            "kind": "im" if im else "mpim" if mpim else "group" if private else "channel",
            "is_member": bool(item.get("is_member", im or mpim)), "user_id": item.get("user") if im else None}


def _message(item) -> dict:
    return {"ts": item.get("ts"), "user_id": item.get("user"), "text": item.get("text") or "",
            "thread_ts": item.get("thread_ts"), "reply_count": int(item.get("reply_count") or 0),
            "bot": from_bot(item), "subtype": item.get("subtype")}


def _match(item) -> dict:
    channel = item.get("channel") or {}
    return {"conversation_id": channel.get("id"), "conversation_name": channel.get("name"), "user_id": item.get("user"),
            "username": item.get("username"), "ts": item.get("ts"), "text": item.get("text") or "",
            "permalink": item.get("permalink")}


class Slack:
    def __init__(self, user_token, *, transport=None, timeout=20):
        self._token, self._transport, self._timeout = user_token, transport, timeout

    def _call(self, method, **params):
        return _request(method, self._token, params, self._transport, self._timeout)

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
        """Messages oldest first; with ``thread_ts`` those of that thread."""
        method, thread = ("replies", {"ts": thread_ts}) if thread_ts else ("history", {})
        body = self._call("conversations." + method, channel=channel_id, **thread, limit=limit, oldest=oldest,
                          latest=latest)
        messages = [_message(item) for item in body.get("messages") or []]
        messages.sort(key=lambda message: float(message["ts"] or 0))
        return {"messages": messages, "has_more": bool(body.get("has_more"))}

    def search(self, query, *, count, page=1):
        body = self._call("search.messages", query=query, count=count, page=page).get("messages") or {}
        paging = body.get("paging") or {}
        return {"matches": [_match(item) for item in body.get("matches") or []],
                "total": int(paging.get("total") or body.get("total") or 0),
                "page": int(paging.get("page") or page), "pages": int(paging.get("pages") or 1)}

    def user(self, user_id):
        item = self._call("users.info", user=user_id).get("user") or {}
        profile = item.get("profile") or {}
        name = (profile.get("display_name") or profile.get("real_name") or item.get("real_name") or item.get("name")
                or user_id)
        return {"id": item.get("id") or user_id, "name": name, "bot": bool(item.get("is_bot"))}

    def open_dm(self, user_id):
        channel = self._call("conversations.open", users=user_id).get("channel") or {}
        return {"conversation_id": channel.get("id")}

    def post(self, channel_id, text, thread_ts=None):
        validate_payload(channel_id, text)
        body = self._call("chat.postMessage", channel=channel_id, text=text, thread_ts=thread_ts)
        return {"conversation_id": body.get("channel") or channel_id, "ts": body.get("ts")}

    def revoke(self):
        return {"revoked": bool(self._call("auth.revoke").get("revoked"))}


def open_socket_url(app_token, *, transport=None) -> str:
    """A single-use Socket Mode address."""
    url = _request("apps.connections.open", app_token, {}, transport).get("url")
    if not isinstance(url, str) or not url.startswith("wss://"):
        raise DomainError("slack_error", "Slack gave no usable connection address")
    return url
