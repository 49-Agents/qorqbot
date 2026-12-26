"""Host client of the personal WhatsApp connector's read interface.

The connector answers four read-only requests on its own private Unix socket, the read socket of the binding: GET
``/status``, ``/chats``, ``/messages`` and ``/changes``. This client sends exactly those, with the checks the connector's own
read tool made before it asked. The host can narrow a message page and preview long text. It holds no approval or access logic: the
host operation ``whatsapp_read`` (``operations.py``) decides who may read, and the connector decides what the index holds.

Nothing here reads the session keys, marks a chat read or sends. A request that fails says one fixed sentence and never
quotes the query.
"""

from __future__ import annotations

import base64
from collections import Counter
from datetime import datetime
import http.client
import hashlib
import json
import re
import unicodedata
from urllib.parse import urlencode

from qorqut_operations.contracts import DomainError
from qorqut_operations.near_spelling import near_spellings, stands
from qorqut_system import channel

ACTIONS = ("status", "chats", "messages", "changes", "sent")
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
    after, limit = args.get("after", 0), args.get("limit") or (5 if action == "sent" else DEFAULT_LIMIT)
    since = args.get("since")
    texts = (chat_id, query, before, after_chat)
    if (not all(isinstance(value, str) for value in texts) or type(after) is not int or type(limit) is not int
            or not 1 <= limit <= 100 or after < 0 or len(query) > 256 or len(chat_id) > 256 or len(before) > 1024
            or len(after_chat) > 1024 or (action == "sent" and limit > 20)):
        raise DomainError("validation_error", BOUNDS)
    if action == "messages" and not chat_id and not query:
        raise DomainError("validation_error", "messages requires chat_id or query")
    if before and not _page_key(before):
        raise DomainError("validation_error", "invalid before cursor")
    request = {"action": action, "chat_id": chat_id, "query": query, "before": before, "after_chat": after_chat,
               "after": after, "limit": limit}
    if action == "sent":
        kind = args.get("kind", "")
        if kind not in ("", "text", "image", "video", "audio", "document"):
            raise DomainError("validation_error", BOUNDS)
        request["kind"] = kind
        if "message_id" in args:
            identity = args["message_id"]
            if not isinstance(identity, str) or len(identity) > 256:
                raise DomainError("validation_error", BOUNDS)
            request["message_id"] = identity
        if "sha256" in args:
            digest = args["sha256"]
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                raise DomainError("validation_error", BOUNDS)
            request["sha256"] = digest
    if since is not None:
        if action not in ("chats", "sent"):
            raise DomainError("validation_error", BOUNDS)
        request["since"] = _since_seconds(since)
    return request


def _since_seconds(value, field="since") -> int:
    """A chat or message bound as Unix seconds: an integer of 0 or more, or an ISO-8601 time that carries a UTC offset.

    A naive time, a date alone, a bool, a float or a time before 1970 is refused with the one fixed bounds sentence."""
    if type(value) is int and 0 <= value < 2**63:
        return value
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
            if moment.tzinfo is not None:
                seconds = int(moment.timestamp())
                if 0 <= seconds < 2**63:
                    return seconds
        except (ValueError, OSError, OverflowError):
            pass
    raise DomainError("validation_error", f"{field} takes integer Unix seconds or an ISO time with offset")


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


PREVIEW_CHARS = 180


def _position(seconds, chat, identity):
    """Exclusive (sent_at, chat_id, id) key used by native/store.go, newest first."""
    raw = json.dumps({"Time": seconds, "Chat": chat, "ID": identity}, ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


def message_request(args):
    """Translate host-only filters into one native read, using the existing index and access rules."""
    request = dict(args)
    action = request.get("action")
    if "full_text" in request:
        if action not in ("messages", "changes") or type(request.pop("full_text")) is not bool:
            raise DomainError("validation_error", BOUNDS)
    if not {"message_id", "sent_at", "text_offset", "sent_from", "sent_until"}.intersection(request):
        return request
    if action != "messages":
        raise DomainError("validation_error", BOUNDS)
    if {"message_id", "sent_at", "text_offset"}.intersection(request):
        offset = request.pop("text_offset", 0)
        if type(offset) is not int or offset < 0:
            raise DomainError("validation_error", BOUNDS)
        chat, identity, sent = request.get("chat_id"), request.pop("message_id", None), request.pop("sent_at", None)
        if (not isinstance(chat, str) or not chat or not isinstance(identity, str) or not identity
                or type(sent) is not int or not 0 <= sent < 2**63 or set(request) - {"action", "chat_id"}):
            raise DomainError("validation_error", "Open one message with chat_id, message_id and sent_at only")
        # The immediate successor under SQLite BINARY collation includes this exact id even on a tied timestamp.
        # Always check the resulting triple: if removed, the preceding row must never stand in for it.
        request.update(before=_position(sent, chat, identity + "\x00"), limit=1)
    else:
        start = _since_seconds(request.pop("sent_from", 0), "sent_from")
        if "sent_until" in request:
            end = _since_seconds(request.pop("sent_until"), "sent_until")
            if end <= start:
                raise DomainError("validation_error", "sent_until takes integer Unix seconds or an ISO time with offset; "
                                  "it must be after sent_from")
            if not request.get("before"):
                # A nonempty chat id sorts after this sentinel at the exclusive end second.
                request["before"] = _position(end, "\x00", "\x00")
    return request


def _preview(message, query):
    text = message.get("text")
    width = max(PREVIEW_CHARS, len(query))
    if not isinstance(text, str) or len(text) <= width:
        return message
    # The native literal search folds ASCII case. Keep the hit visible even far into a long caption.
    match = re.search(re.escape(query), text, re.ASCII | re.IGNORECASE) if query else None
    offset = max(0, min(len(text) - width, match.start() - (width - len(query)) // 2)) if match else 0
    return {**message, "text": text[offset:offset + width], "text_truncated": True,
            "text_offset": offset, "text_length": len(text)}


def message_view(args, page):
    """Apply only to the privacy-filtered result. No text is cached across reads."""
    action = args["action"]
    if action == "changes" and not args.get("full_text") and isinstance(page.get("changes"), list):
        return {**page, "changes": [{**row, "message": _preview(row["message"], "")}
                                    if isinstance(row.get("message"), dict) else row for row in page["changes"]]}
    if action != "messages" or not isinstance(page.get("messages"), list):
        return page
    messages = page["messages"]
    if "message_id" in args:
        key = args["chat_id"], args["message_id"], args["sent_at"]
        for message in messages:
            if (message.get("chat_id"), message.get("id"), message.get("sent_at")) == key:
                offset = args.get("text_offset", 0)
                if offset:
                    text = message.get("text", "")
                    if offset > len(text):
                        raise DomainError("validation_error", BOUNDS)
                    message = {**message, "text": text[offset:], "text_offset": offset, "text_length": len(text)}
                return {"messages": [message]}
        return {"messages": []}
    result = dict(page)
    if "sent_from" in args or "sent_until" in args:
        start = _since_seconds(args.get("sent_from", 0), "sent_from")
        end = _since_seconds(args["sent_until"], "sent_until") if "sent_until" in args else 2**63
        if any(m["sent_at"] < start for m in messages):
            result.pop("next_before", None)
        messages = [m for m in messages if start <= m["sent_at"] < end]
    result["messages"] = messages if args.get("full_text") else [_preview(m, args.get("query", "")) for m in messages]
    return result


def search_messages(client, args, rules):
    """One page of the messages that hold the query. When a search of one chat or one period finds none, ``left_out``
    counts what each of those limits kept out, by making the same read without it."""
    from . import privacy

    pages = {}

    def read(request):
        native = message_request(request)
        key = json.dumps(native, sort_keys=True)
        if key not in pages:        # the connector's page already holds what sent_from drops from it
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
                left_out.append({"why": name, "matches": len(page["messages"]),
                                 **({"more": True} if page.get("next_before") else {}), "with": wider})
    return {**answer, "left_out": left_out} if left_out else answer


SHARED_FIELDS = ("chat_id", "state", "edited", "source")     # said once for a page: what most of its messages hold
SPEAKER_FIELDS = ("sender", "sender_name", "from_me")        # said once for each speaker of a page
ROW_FIELDS = ("sent_at", "kind", "text", "id")               # in every row, around the speaker's label
COLUMNS = ("sent_at", "who", "kind", "text", "id", "more")


def speaker_page(page, limit):
    """A page of one chat's messages with its repeated facts said once: ``shared`` holds what every message has unless its row
    says otherwise, ``speakers`` each sender under a short label, and each message is a row of ``columns``; ``more`` holds its
    other fields. Every field of every message can be read back exactly: the row's value where it has one, else the shared one.

    ``page`` stays as it is when it holds several chats, when this form is not shorter, or when it is over ``limit``
    characters: the transport shortens a long result, and must not cut the columns off a row."""
    messages = page.get("messages")
    needed = ("chat_id", *SPEAKER_FIELDS, *ROW_FIELDS)
    if (not messages or any(field not in message for message in messages for field in needed)
            or len({message["chat_id"] for message in messages}) != 1):
        return page
    shared = {}
    for key in SHARED_FIELDS:
        if all(key in message for message in messages):     # a row could not say that it lacks a shared field
            most, *next_most = Counter(message[key] for message in messages).most_common(2)
            # A tie goes to the first message's value.
            shared[key] = messages[0][key] if next_most and next_most[0][1] == most[1] else most[0]
    labels, speakers, rows = {}, {}, []
    for message in messages:
        speaker = {key: message[key] for key in SPEAKER_FIELDS}
        who = json.dumps(speaker)       # one label for each exact sender, never merged by name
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


_FOLD = str.maketrans({"ı": "i", "ə": "e", "æ": "ae", "ø": "o", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "ŋ": "n", "ħ": "h"})
_MATCHES = ("exact", "folded", "prefix", "contains", "words")


def _fold(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value.casefold().translate(_FOLD))
                   if not unicodedata.category(c).startswith("M"))


def _match(query, name, identity):
    folded_query, folded_name = _fold(query), _fold(name)
    if query == name:
        return 0
    if folded_query == folded_name:
        return 1
    if folded_name and (folded_name.startswith(folded_query) or
                        (len(folded_name) >= 4 and folded_query.startswith(folded_name))):
        return 2
    if folded_query in folded_name or query in identity:
        return 3
    words = folded_query.split()
    if len(words) > 1 and all(stands(word, folded_name) for word in words):
        return 4
    return None


def _people(client, request, rules):
    """Every visible chat of the connector's list as ``(ids, rows)``, one entry for all the ids of one person."""
    from . import privacy

    request = {**request, "query": "", "after_chat": "", "limit": 100}
    rows, seen = [], set()
    while True:
        page = privacy.filter_read("chats", client.read(request), rules)
        rows.extend(page.get("chats", []))
        next_cursor = page.get("next_after")
        if not next_cursor:
            break
        if next_cursor in seen:
            raise DomainError("external_result_invalid", INVALID)
        seen.add(next_cursor)
        request["after_chat"] = next_cursor

    groups = []
    for row in rows:
        ids = {row["id"], *row.get("aliases", [])}
        overlapping = [group for group in groups if group[0] & ids]
        members = [row]
        for group in overlapping:
            ids.update(group[0])
            members.extend(group[1])
            groups.remove(group)
        groups.append((ids, members))
    # A person the owner hid under one id is hidden under every other id too.
    hidden = privacy.rule_ids(rules, (privacy.HIDDEN,))
    return [group for group in groups if not group[0] & hidden]


def _newest(members):
    return max(members, key=lambda row: (row.get("last_message_at", 0), row["id"]))


def _ranked(query, groups):
    """The people whose name or id matches, the best match first and then the newest activity."""
    matches = []
    for ids, members in groups:
        kinds = [kind for row in members if (kind := _match(query, row.get("name", ""), row["id"])) is not None]
        if not kinds:
            continue
        newest = _newest(members)
        result = {**newest, "aliases": sorted(ids - {newest["id"]}), "match": _MATCHES[min(kinds)]}
        matches.append(result)
    matches.sort(key=lambda row: (_MATCHES.index(row["match"]), -row.get("last_message_at", 0), row["id"]))
    return matches


def _with_sends(answer, people, sent):
    """On every chat the answer offers, the matches and those spelled alike, what ``sent`` says of it."""
    if sent:
        near = answer.get("near_spellings", {}).get("words", ())
        offered = [*answer["chats"], *(place for word in near for place in word["in"])]
        ids = {identity: group for group, _ in people for identity in group}
        for place, value in zip(offered, sent([ids[place["id"]] for place in offered])):
            place["qorqbot_sent"] = value
    return answer


def search_chats(client, args, rules, sent=None):
    """Search all visible connector pages before ranking and merging aliases. When no name holds the query, the answer names
    the chats whose names are spelled alike, apart from the matches and without a ``match``, and says what ``since`` hid.

    ``sent`` takes the id sets of the chats offered and answers for each what Qorqbot sent there (``chat_sends``)."""
    checked = check_arguments(args)
    query, limit, cursor = checked["query"], args.get("limit") or 10, checked["after_chat"]
    fingerprint = hashlib.sha256(json.dumps([query, checked.get("since")], ensure_ascii=False).encode()).hexdigest()
    offset = 0
    if cursor:
        try:
            key = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            if key.get("search") != fingerprint or type(key.get("offset")) is not int or key["offset"] < 0:
                raise ValueError
            offset = key["offset"]
        except (ValueError, TypeError, AttributeError):
            raise DomainError("validation_error", BOUNDS) from None
    people = _people(client, checked, rules)
    matches = _ranked(query, people)
    answer = {"chats": matches[offset:offset + limit]}
    if offset + limit < len(matches):
        key = {"search": fingerprint, "offset": offset + limit}
        answer["next_after"] = base64.urlsafe_b64encode(json.dumps(key, separators=(",", ":")).encode()).decode().rstrip("=")
    if offset or any(row["match"] == "words" or stands(_fold(query), _fold(row.get("name", ""))) for row in matches):
        return _with_sends(answer, people, sent)
    if not matches and checked.get("since"):
        people = _people(client, {key: value for key, value in checked.items() if key != "since"}, rules)
        if older := _ranked(query, people):
            answer["left_out"] = [{"why": "since", "matches": min(len(older), limit),
                                   **({"more": True} if len(older) > limit else {}),
                                   "with": {key: value for key, value in args.items() if key != "since"}}]
    matched, names = {row["id"] for row in matches}, []
    for newest, members in sorted(((_newest(members), members) for _, members in people),
                                  key=lambda person: -person[0].get("last_message_at", 0)):
        if newest["id"] not in matched:
            place = {"id": newest["id"], "name": newest.get("name", "")}
            names.extend((place, row.get("name", "")) for row in members)
    near = near_spellings(query, names)
    return _with_sends({**answer, "near_spellings": near} if near else answer, people, sent)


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
