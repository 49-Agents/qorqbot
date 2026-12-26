from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import unicodedata
from collections import Counter
from contextlib import closing
from datetime import datetime
from urllib.parse import urlencode

from qorqut_operations.contracts import DomainError
from qorqut_operations.near_spelling import near_spellings, stands
from qorqut_system import channel

from .client import UnixConnection

ACTIONS = ("status", "chats", "messages", "changes", "sent")
RESPONSE_LIMIT = 16 << 20
TIMEOUT = 15.0
DEFAULT_LIMIT = 50
PREVIEW_CHARS = 180
BOUNDS = "invalid query or page bounds"
UNAVAILABLE = "personal WhatsApp reader is unavailable; check the connector service"
FAILED = "personal WhatsApp read failed; check arguments and connector status"
INVALID = "invalid connector response"


def _bad(message=BOUNDS) -> DomainError:
    return DomainError("validation_error", message)


def check_arguments(args: dict) -> dict:
    """The request with its defaults, by the rules of native/api.go; the key order is the query string order."""
    action = args.get("action")
    if action not in ACTIONS:
        raise _bad("invalid action")
    texts = [args.get(key, "") for key in ("chat_id", "query", "before", "after_chat")]
    after, limit = args.get("after", 0), args.get("limit") or (5 if action == "sent" else DEFAULT_LIMIT)
    if (not all(isinstance(value, str) for value in texts) or type(after) is not int or type(limit) is not int
            or not 1 <= limit <= (20 if action == "sent" else 100) or after < 0
            or any(len(value) > most for value, most in zip(texts, (256, 256, 1024, 1024)))):
        raise _bad()
    chat_id, query, before, after_chat = texts
    if action == "messages" and not chat_id and not query:
        raise _bad("messages requires chat_id or query")
    if before and not _page_key(before):
        raise _bad("invalid before cursor")
    request = {"action": action, "chat_id": chat_id, "query": query, "before": before, "after_chat": after_chat,
               "after": after, "limit": limit}
    if action == "sent":
        kind = args.get("kind", "")
        if kind not in ("", "text", "image", "video", "audio", "document"):
            raise _bad()
        request["kind"] = kind
        if "message_id" in args:
            identity = request["message_id"] = args["message_id"]
            if not isinstance(identity, str) or len(identity) > 256:
                raise _bad()
        if "sha256" in args:
            digest = request["sha256"] = args["sha256"]
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise _bad()
    since = args.get("since")
    if since is not None:
        if action not in ("chats", "sent"):
            raise _bad()
        request["since"] = _since_seconds(since)
    return request


def _since_seconds(value, field="since") -> int:
    if type(value) is int and 0 <= value < 2**63:
        return value
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
            if moment.tzinfo is not None and 0 <= (seconds := int(moment.timestamp())) < 2**63:
                return seconds
        except (ValueError, OSError, OverflowError):
            pass
    raise _bad(f"{field} takes integer Unix seconds or an ISO time with offset")


def _page_key(cursor: str) -> bool:
    """Unpadded URL-safe base64 of an object naming a chat and an id, names in any case."""
    if "=" in cursor:
        return False
    try:
        key = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
    except ValueError:
        return False
    if not isinstance(key, dict):
        return False
    named = {name.lower(): value for name, value in key.items()}
    return all(isinstance(named.get(name), str) and named[name] for name in ("id", "chat"))


def _token(value: dict) -> str:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


def _position(seconds, chat, identity) -> str:
    """Exclusive (sent_at, chat_id, id) key of native/store.go, newest first."""
    return _token({"Time": seconds, "Chat": chat, "ID": identity})


def message_request(args):
    request = dict(args)
    action = request.get("action")
    if "full_text" in request:
        if action not in ("messages", "changes") or type(request.pop("full_text")) is not bool:
            raise _bad()
    exact = request.keys() & {"message_id", "sent_at", "text_offset"}
    if not exact and not request.keys() & {"sent_from", "sent_until"}:
        return request
    if action != "messages":
        raise _bad()
    if exact:
        offset = request.pop("text_offset", 0)
        if type(offset) is not int or offset < 0:
            raise _bad()
        chat, identity, sent = request.get("chat_id"), request.pop("message_id", None), request.pop("sent_at", None)
        if (not isinstance(chat, str) or not chat or not isinstance(identity, str) or not identity
                or type(sent) is not int or not 0 <= sent < 2**63 or request.keys() - {"action", "chat_id"}):
            raise _bad("Open one message with chat_id, message_id and sent_at only")
        # The next id in binary collation, so the wanted row is the first even on a tied second.
        request.update(before=_position(sent, chat, identity + "\x00"), limit=1)
        return request
    start = _since_seconds(request.pop("sent_from", 0), "sent_from")
    if "sent_until" in request:
        end = _since_seconds(request.pop("sent_until"), "sent_until")
        if end <= start:
            raise _bad("sent_until takes integer Unix seconds or an ISO time with offset; it must be after sent_from")
        if not request.get("before"):
            request["before"] = _position(end, "\x00", "\x00")
    return request


def _preview(message, query):
    text = message.get("text")
    width = max(PREVIEW_CHARS, len(query))
    if not isinstance(text, str) or len(text) <= width:
        return message
    # The helper's search folds ASCII case only.
    hit = re.search(re.escape(query), text, re.ASCII | re.IGNORECASE) if query else None
    offset = max(0, min(len(text) - width, hit.start() - (width - len(query)) // 2)) if hit else 0
    return {**message, "text": text[offset:offset + width], "text_truncated": True,
            "text_offset": offset, "text_length": len(text)}


def message_view(args, page):
    action = args["action"]
    if action == "changes" and not args.get("full_text") and isinstance(page.get("changes"), list):
        return {**page, "changes": [{**row, "message": _preview(row["message"], "")}
                                    if isinstance(row.get("message"), dict) else row for row in page["changes"]]}
    if action != "messages" or not isinstance(page.get("messages"), list):
        return page
    messages = page["messages"]
    if "message_id" in args:
        wanted = args["chat_id"], args["message_id"], args["sent_at"]
        for message in messages:
            if (message.get("chat_id"), message.get("id"), message.get("sent_at")) != wanted:
                continue
            if offset := args.get("text_offset", 0):
                text = message.get("text", "")
                if offset > len(text):
                    raise _bad()
                message = {**message, "text": text[offset:], "text_offset": offset, "text_length": len(text)}
            return {"messages": [message]}
        return {"messages": []}
    result = dict(page)
    if "sent_from" in args or "sent_until" in args:
        start = _since_seconds(args.get("sent_from", 0), "sent_from")
        end = _since_seconds(args["sent_until"], "sent_until") if "sent_until" in args else 2**63
        if any(message["sent_at"] < start for message in messages):
            result.pop("next_before", None)
        messages = [message for message in messages if start <= message["sent_at"] < end]
    result["messages"] = messages if args.get("full_text") else [_preview(m, args.get("query", "")) for m in messages]
    return result


def search_messages(client, args, rules):
    from . import privacy

    pages = {}

    def read(request):
        native = message_request(request)
        key = json.dumps(native, sort_keys=True)
        if key not in pages:
            pages[key] = privacy.filter_read("messages", client.read(native), rules)
        return message_view(request, pages[key])

    answer, left_out = read(args), []
    if answer.get("messages") or answer.get("next_before") or args.get("before"):
        return answer
    for name in ("sent_from", "sent_until", "chat_id"):
        if name in args:
            wider = {key: value for key, value in args.items() if key != name}
            page = read(wider)
            if page.get("messages"):
                more = {"more": True} if page.get("next_before") else {}
                left_out.append({"why": name, "matches": len(page["messages"]), **more, "with": wider})
    return {**answer, "left_out": left_out} if left_out else answer


SHARED_FIELDS = ("chat_id", "state", "edited", "source")
SPEAKER_FIELDS = ("sender", "sender_name", "from_me")
ROW_FIELDS = ("sent_at", "kind", "text", "id")
COLUMNS = ("sent_at", "who", "kind", "text", "id", "more")


def speaker_page(page, limit):
    """One chat's page with repeated facts said once, unless that is not shorter or exceeds `limit` characters."""
    messages = page.get("messages")
    needed = ("chat_id", *SPEAKER_FIELDS, *ROW_FIELDS)
    if (not messages or any(field not in message for message in messages for field in needed)
            or len({message["chat_id"] for message in messages}) != 1):
        return page
    shared = {}
    for key in SHARED_FIELDS:
        if all(key in message for message in messages):  # a row cannot say that it lacks a shared field
            most, *rest = Counter(message[key] for message in messages).most_common(2)
            shared[key] = messages[0][key] if rest and rest[0][1] == most[1] else most[0]
    labels, speakers, rows = {}, {}, []
    for message in messages:
        speaker = {key: message[key] for key in SPEAKER_FIELDS}
        who = json.dumps(speaker)
        if who not in labels:
            side = "Me" if speaker["from_me"] else "Other"
            labels[who] = side + str(1 + sum(label.startswith(side) for label in labels.values()))
            speakers[labels[who]] = speaker
        row = [message["sent_at"], labels[who], message["kind"], message["text"], message["id"]]
        more = {key: value for key, value in message.items()
                if key not in needed and (key not in shared or value != shared[key])}
        rows.append([*row, more] if more else row)
    compact = {"shared": shared, "speakers": speakers, "columns": list(COLUMNS), "messages": rows,
               **{key: value for key, value in page.items() if key != "messages"}}
    size = len(json.dumps(compact, separators=(",", ":")))
    return compact if size <= limit and size < len(json.dumps(page, separators=(",", ":"))) else page


_FOLD = str.maketrans({"ı": "i", "ə": "e", "æ": "ae", "ø": "o", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "ŋ": "n",
                       "ħ": "h"})
_MATCHES = ("exact", "folded", "prefix", "contains", "words")


def _fold(value):
    return "".join(char for char in unicodedata.normalize("NFKD", value.casefold().translate(_FOLD))
                   if not unicodedata.category(char).startswith("M"))


def _match(query, name, identity):
    """Index into _MATCHES, or None."""
    wanted, have = _fold(query), _fold(name)
    if query == name:
        return 0
    if wanted == have:
        return 1
    if have and (have.startswith(wanted) or (len(have) >= 4 and wanted.startswith(have))):
        return 2
    if wanted in have or query in identity:
        return 3
    words = wanted.split()
    if len(words) > 1 and all(stands(word, have) for word in words):
        return 4
    return None


def chat_pages(client, request):
    seen = set()
    while True:
        page = client.read(request)
        yield page
        cursor = page.get("next_after")
        if not cursor:
            return
        if cursor in seen:
            raise DomainError("external_result_invalid", INVALID)
        seen.add(cursor)
        request = {**request, "after_chat": cursor}


def _people(client, request, rules):
    from . import privacy

    groups = []
    request = {**request, "query": "", "after_chat": "", "limit": 100}
    for page in chat_pages(client, request):
        for row in privacy.filter_read("chats", page, rules).get("chats", []):
            ids, members = {row["id"], *row.get("aliases", [])}, [row]
            for group in [group for group in groups if group[0] & ids]:
                ids |= group[0]
                members += group[1]
                groups.remove(group)
            groups.append((ids, members))
    hidden = privacy.rule_ids(rules, (privacy.HIDDEN,))
    return [group for group in groups if not group[0] & hidden]


def _newest(members):
    return max(members, key=lambda row: (row.get("last_message_at", 0), row["id"]))


def _ranked(query, groups):
    matches = []
    for ids, members in groups:
        kinds = [kind for row in members if (kind := _match(query, row.get("name", ""), row["id"])) is not None]
        if kinds:
            newest = _newest(members)
            matches.append({**newest, "aliases": sorted(ids - {newest["id"]}), "match": _MATCHES[min(kinds)]})
    matches.sort(key=lambda row: (_MATCHES.index(row["match"]), -row.get("last_message_at", 0), row["id"]))
    return matches


def search_chats(client, args, rules, sent=None):
    """Rank over all visible chats; `sent` maps a list of id sets to what was sent to each."""
    checked = check_arguments(args)
    query, limit, cursor = checked["query"], args.get("limit") or 10, checked["after_chat"]
    fingerprint = hashlib.sha256(json.dumps([query, checked.get("since")], ensure_ascii=False).encode()).hexdigest()
    offset = 0
    if cursor:
        try:
            key = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            offset = key.get("offset")
            if key.get("search") != fingerprint or type(offset) is not int or offset < 0:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise _bad() from None
    people = _people(client, checked, rules)
    matches = _ranked(query, people)
    answer = {"chats": matches[offset:offset + limit]}
    if offset + limit < len(matches):
        answer["next_after"] = _token({"search": fingerprint, "offset": offset + limit})
    if not offset and not any(row["match"] == "words" or stands(_fold(query), _fold(row.get("name", "")))
                              for row in matches):
        if not matches and checked.get("since"):
            people = _people(client, {key: value for key, value in checked.items() if key != "since"}, rules)
            if older := _ranked(query, people):
                more = {"more": True} if len(older) > limit else {}
                wider = {key: value for key, value in args.items() if key != "since"}
                answer["left_out"] = [{"why": "since", "matches": min(len(older), limit), **more, "with": wider}]
        matched, names = {row["id"] for row in matches}, []
        ordered = sorted(((_newest(members), members) for _, members in people),
                         key=lambda person: -person[0].get("last_message_at", 0))
        for newest, members in ordered:
            if newest["id"] not in matched:
                place = {"id": newest["id"], "name": newest.get("name", "")}
                names.extend((place, row.get("name", "")) for row in members)
        if near := near_spellings(query, names):
            answer["near_spellings"] = near
    if sent:
        words = answer.get("near_spellings", {}).get("words", ())
        offered = [*answer["chats"], *(place for word in words for place in word["in"])]
        ids = {identity: group for group, _ in people for identity in group}
        for place, value in zip(offered, sent([ids[place["id"]] for place in offered])):
            place["qorqbot_sent"] = value
    return answer


class _ChannelConnection(UnixConnection):
    def connect(self):
        self.sock = channel.new_socket()
        channel.connect_socket(self.sock, self._path, timeout=self.timeout)


class ReadClient:
    def __init__(self, path):
        self.socket = path

    def read(self, args: dict) -> dict:
        request = check_arguments(args)
        target = f"/{request.pop('action')}?{urlencode(request)}"
        with closing(_ChannelConnection(self.socket, TIMEOUT)) as connection:
            try:
                connection.connect()
                connection.request("GET", target)
                reply = connection.getresponse()
                data = reply.read(RESPONSE_LIMIT + 1)
            except (OSError, http.client.HTTPException):
                raise DomainError("operation_unavailable", UNAVAILABLE) from None
        if reply.status != 200:
            raise DomainError("operation_failed", FAILED)
        try:
            value = json.loads(data) if len(data) <= RESPONSE_LIMIT else None
        except ValueError:
            value = None
        if not isinstance(value, dict):
            raise DomainError("external_result_invalid", INVALID)
        return value
