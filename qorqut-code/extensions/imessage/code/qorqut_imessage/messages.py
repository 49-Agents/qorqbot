from __future__ import annotations

import base64
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import quote

from qorqut_operations.contracts import DomainError
from qorqut_system import platform
from qorqut_whatsapp.privacy import HIDDEN, PRIVATE_MODES, SEND_ONLY, rule_ids
from qorqut_whatsapp.reader import BOUNDS, _position, check_arguments

TIMEOUT = 15.0
NOT_MAC = "iMessage works only on a Mac: it uses the Messages app of the computer Qorqbot runs on."
NEEDS_ACCESS = ("macOS does not let Qorqbot read Messages. On the Mac, open System Settings > Privacy & Security > Full Disk "
                "Access, switch on Qorqbot (or Terminal, if Qorqbot was started there), and start Qorqbot again.")
NO_MESSAGES = "The Messages app has not been used on this Mac yet. Open it and sign in first."
UNREADABLE = "The Messages database could not be read. Try again in a moment."
TOO_SLOW = "Reading Messages took too long. Narrow it with chat_id or sent_until."
COVERAGE = ("The messages this Mac holds: those from before Messages was set up here, deleted ones and ones kept only in "
            "iCloud can be missing. Chats are named by phone number or email address; contact names are not known.")
SENDING_NOTE = ("This read tool cannot send. Propose a message with the imessage_send operation, and it is sent after the "
                "owner approves it.")

_EPOCH = 978307200  # 2001-01-01, where the database's times start
_GROUP = 43  # chat.style
_FILTERED = re.compile(r"\([a-z_]+\)$")  # a filtered text's chat: "+15551230001(smsft)"
# date is nanoseconds since 2001, whole seconds in rows of an old macOS.
_SECONDS = f"(CASE WHEN m.date > 1000000000000 THEN m.date / 1000000000 ELSE m.date END + {_EPOCH})"
# Link previews and app data are attachments too, and are left out.
_FILES = ("FROM message_attachment_join f JOIN attachment a ON a.ROWID = f.attachment_id "
          "WHERE COALESCE(a.transfer_name, '') NOT LIKE '%.pluginPayloadAttachment'")
_KIND = ("CASE WHEN m.associated_message_type BETWEEN 2000 AND 3999 THEN 'reaction' ELSE COALESCE("
         f"(SELECT file_kind(a.mime_type, a.uti) {_FILES} AND f.message_id = m.ROWID ORDER BY a.ROWID LIMIT 1), 'text') END")
_MATCHES = "instr(lower(message_text(m.text, m.attributedBody)), lower(?)) > 0"
_LISTED = "IN (SELECT value FROM json_each(?))"


def text_of(text, body) -> str:
    """``attributedBody``, an archived attributed string, holds the words where ``text`` is empty."""
    if not text and body:
        _, marker, rest = bytes(body).partition(b"\x84\x01+")
        if marker and rest:
            # Length: one byte, or 0x81 / 0x82 and then 2 / 4 bytes, low byte first.
            width = {0x81: 2, 0x82: 4}.get(rest[0], 0)
            size = int.from_bytes(rest[1:1 + width], "little") if width else rest[0]
            text = rest[1 + width:1 + width + size].decode("utf-8", "replace")
    return (text or "").replace("\ufffc", "")  # the mark that stands for a file


def file_kind(mime, uti) -> str:
    kind = (mime or "").partition("/")[0]
    if kind in ("image", "video", "audio"):
        return kind
    return "audio" if "audio" in (uti or "") else "document"


def _cursor(seconds, identity) -> str:
    raw = json.dumps({"Activity": seconds, "ID": identity}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


def _decoded(cursor, *names) -> tuple:
    """The named values of a page cursor: an int, then strings."""
    try:
        key = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        found = tuple(key[name] for name in names)
        if type(found[0]) is int and all(isinstance(item, str) for item in found[1:]):
            return found
    except (ValueError, KeyError, TypeError):
        pass
    raise DomainError("validation_error", BOUNDS)


def _group_name(people) -> str:
    if not people:
        return "Unnamed group"
    return "Group: " + ", ".join(people[:3]) + (", …" if len(people) > 3 else "")


class Messages:
    def __init__(self, path=None, rules=()):
        self.path = Path(path) if path is not None else Path.home() / "Library" / "Messages" / "chat.db"
        self._hidden, self._silent = rule_ids(rules, (HIDDEN,)), rule_ids(rules, PRIVATE_MODES)
        self._send_only = rule_ids(rules, (SEND_ONLY,))
        self._known = None

    @contextmanager
    def _open(self):
        if platform.family() != "mac":
            raise DomainError("operation_unavailable", NOT_MAC)
        db, deadline = None, time.monotonic() + TIMEOUT
        try:
            db = sqlite3.connect(f"file:{quote(str(self.path))}?mode=ro", uri=True, timeout=5)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=1")
            db.create_function("message_text", 2, text_of, deterministic=True)
            db.create_function("file_kind", 2, file_kind, deterministic=True)
            db.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
            yield db
        except sqlite3.Error:
            if time.monotonic() > deadline:
                raise DomainError("operation_failed", TOO_SLOW) from None
            raise self._refusal() from None
        finally:
            if db is not None:
                db.close()

    def _refusal(self) -> DomainError:
        """SQLite does not say why; opening the file does."""
        message = UNREADABLE
        try:
            with self.path.open("rb"):
                pass
        except FileNotFoundError:
            message = NO_MESSAGES
        except PermissionError:
            message = NEEDS_ACCESS
        except OSError:
            pass
        return DomainError("operation_unavailable", message, retryable=message == UNREADABLE)

    def check(self) -> None:
        with self._open() as db:
            db.execute("SELECT 1 FROM message LIMIT 1").fetchone()

    def _chats(self, db) -> dict:
        """By id, hidden ones included: rows per service and spelling are one chat, so a rule covers them all."""
        if self._known is not None:
            return self._known
        members, found = {}, {}
        for chat_row, handle in db.execute(
                "SELECT j.chat_id, h.id FROM chat_handle_join j JOIN handle h ON h.ROWID = j.handle_id ORDER BY j.ROWID"):
            members.setdefault(chat_row, []).append(handle)
        rows = db.execute(
            "SELECT c.ROWID AS row, c.guid, c.chat_identifier, c.display_name, c.service_name, c.style, COALESCE("
            "(SELECT MAX(message_date) FROM chat_message_join WHERE chat_id = c.ROWID), 0) AS date FROM chat c")
        for row in sorted(rows, key=lambda row: (row["date"], row["row"])):  # so the newest row names the chat
            identity = _FILTERED.sub("", row["chat_identifier"] or "")
            if not identity:
                continue
            chat = found.setdefault(identity, {"id": identity, "rows": []})
            chat["rows"].append(row["row"])
            seconds = row["date"] // 10**9 if row["date"] > 10**12 else row["date"]
            people, group = members.get(row["row"], []), row["style"] == _GROUP
            chat.update(guid=row["guid"], service=row["service_name"] or "", is_group=group, members=people,
                        last=seconds + _EPOCH if seconds else 0,
                        name=row["display_name"] or (_group_name(people) if group else identity))
        self._known = found
        return found

    def chat(self, chat_id) -> dict | None:
        """None when unknown or hidden."""
        with self._open() as db:
            chat = self._chats(db).get(chat_id)
        if chat is None or chat_id in self._hidden:
            return None
        return {**chat, "send_only": chat_id in self._send_only}

    def read(self, args: dict) -> dict:
        request = check_arguments(args)
        answer = {"status": self._status, "chats": self._chat_page, "messages": self._message_page,
                  "changes": self._changes, "sent": self._sent}[request["action"]]
        with self._open() as db:
            return answer(db, request)

    def _status(self, db, request):
        newest, count = db.execute("SELECT COALESCE(MAX(ROWID), 0), COUNT(*) FROM message").fetchone()
        return {"connected": True, "read_only_tools": True, "sending_enabled": True, "sending_mode": "owner_approval",
                "sending_note": SENDING_NOTE, "history_complete": False, "coverage": COVERAGE,
                "high_water_cursor": newest, "indexed_messages": count}

    def _chat_page(self, db, request):
        query, since, limit = request["query"].casefold(), request.get("since", 0), request["limit"]
        rows = []
        for identity, chat in self._chats(db).items():
            sealed = identity in self._send_only
            last = 0 if sealed else chat["last"]
            if (identity not in self._hidden and last >= since
                    and (query in chat["name"].casefold() or query in identity.casefold())):
                rows.append({"id": identity, "name": chat["name"], "last_message_at": last, "aliases": [],
                             "is_group": chat["is_group"], "service": chat["service"],
                             **({"send_only": True} if sealed else {})})

        def position(chat):
            return chat["last_message_at"], chat["id"]

        rows.sort(key=position, reverse=True)
        if request["after_chat"]:
            after = _decoded(request["after_chat"], "Activity", "ID")
            rows = [chat for chat in rows if position(chat) < after]
        page = {"chats": rows[:limit]}
        if len(rows) > limit:
            page["next_after"] = _cursor(*position(rows[limit - 1]))
        return page

    def _select(self, db, chat_id, where, values, limit, order="sent_at DESC, chat_id DESC, id DESC"):
        """``(message row, chat id)`` of matching messages in readable chats; ``chat_id`` "" means all."""
        places = json.dumps([[row, identity] for identity, chat in self._chats(db).items()
                             if identity not in self._silent and chat_id in ("", identity) for row in chat["rows"]])
        conditions = "".join(" AND " + condition for condition in where)
        found = db.execute(
            "WITH place AS (SELECT json_extract(value, '$[0]') AS row, json_extract(value, '$[1]') AS id FROM json_each(?)) "
            f"SELECT DISTINCT m.ROWID AS row, place.id AS chat_id, {_SECONDS} AS sent_at, m.guid AS id "
            "FROM place JOIN chat_message_join j ON j.chat_id = place.row JOIN message m ON m.ROWID = j.message_id "
            f"WHERE m.item_type = 0{conditions} ORDER BY {order} LIMIT ?",
            (places, *values, limit))
        return [(row["row"], row["chat_id"]) for row in found]

    def _content(self, db, found) -> list:
        """``(message, files)`` for each ``_select`` result, in order."""
        wanted = json.dumps([row for row, _ in found])
        # The columns for edits and unsending exist since macOS 13.
        columns = {row["name"] for row in db.execute("PRAGMA table_info(message)")}
        edits = ", ".join(f"m.{name}" if name in columns else f"0 AS {name}"
                          for name in ("date_edited", "date_retracted"))
        rows = {row["row"]: row for row in db.execute(
            f"SELECT m.ROWID AS row, m.guid, {_SECONDS} AS sent_at, m.is_from_me, m.error, {_KIND} AS kind, h.id AS sender, "
            f"message_text(m.text, m.attributedBody) AS text, {edits} "
            f"FROM message m LEFT JOIN handle h ON h.ROWID = m.handle_id WHERE m.ROWID {_LISTED}", (wanted,))}
        files = {}
        for item in db.execute("SELECT f.message_id, a.filename, a.transfer_name, a.mime_type, a.uti, a.total_bytes "
                               f"{_FILES} AND f.message_id {_LISTED} ORDER BY a.ROWID", (wanted,)):
            files.setdefault(item["message_id"], []).append(dict(item))
        result = []
        for number, chat_id in found:
            row, held = rows[number], files.get(number, [])
            mine, text = bool(row["is_from_me"]), row["text"]
            # An unsent message keeps its row and loses its words.
            gone = bool(row["date_retracted"] or row["date_edited"] and not text and not held)
            kind = "unsupported" if row["kind"] == "text" and not text.strip() else row["kind"]
            message = {"chat_id": chat_id, "id": row["guid"], "sender": "" if mine else row["sender"] or "",
                       "sender_name": "", "from_me": mine, "sent_at": row["sent_at"],
                       "kind": "deleted" if gone else kind, "text": "" if gone else text,
                       "state": "deleted" if gone else "active", "edited": bool(row["date_edited"]) and not gone,
                       "source": "messages"}
            if mine and row["error"]:
                message["not_delivered"] = True
            if len(held) > 1 and not gone:
                message["more_files"] = [f"{row['guid']}/{place}" for place in range(2, len(held) + 1)]
            result.append((message, [] if gone else held))
        return result

    def _message_page(self, db, request):
        where, values, limit = [], [], request["limit"]
        if request["query"]:
            where.append(_MATCHES)
            values.append(request["query"])
        if request["before"]:
            where.append("(sent_at, place.id, m.guid) < (?, ?, ?)")
            values.extend(_decoded(request["before"], "Time", "Chat", "ID"))
        found = self._content(db, self._select(db, request["chat_id"], where, values, limit + 1))
        page = {"messages": [message for message, _ in found[:limit]]}
        if len(found) > limit:
            last = page["messages"][-1]
            page["next_before"] = _position(last["sent_at"], last["chat_id"], last["id"])
        return page

    def _changes(self, db, request):
        """In storing order: the cursor is the row number, so later edits of passed messages are not told."""
        limit, after = request["limit"], request["after"]
        found = self._select(db, "", ["m.ROWID > ?"], [after], limit + 1, order="m.ROWID, place.id")
        changes = [{"cursor": row, "recorded_at": message["sent_at"], "message": message}
                   for (row, _), (message, _) in zip(found, self._content(db, found[:limit]))]
        return {"changes": changes, "next_after": changes[-1]["cursor"] if changes else after,
                "has_more": len(found) > limit}

    def _sent(self, db, request):
        where, values = ["m.is_from_me = 1", "m.error = 0", "sent_at >= ?"], [request.get("since", 0)]
        for name, condition in (("query", _MATCHES), ("kind", f"{_KIND} = ?"), ("message_id", "m.guid = ?")):
            if request.get(name):
                where.append(condition)
                values.append(request[name])
        chats, messages = self._chats(db), []
        for message, files in self._content(db, self._select(db, request["chat_id"], where, values, request["limit"])):
            if message["state"] != "active":
                continue
            text = message["text"]
            item = {"chat_id": message["chat_id"], "chat_name": chats[message["chat_id"]]["name"], "id": message["id"],
                    "sent_at": message["sent_at"], "kind": message["kind"], "text": text[:1000], "text_length": len(text)}
            if files:
                first = files[0]
                item.update(file_name=first["transfer_name"], size=first["total_bytes"], mime_type=first["mime_type"],
                            can_open=self.file_path(first) is not None)
            messages.append(item)
        return {"messages": messages}

    def files(self, chat_id, message_id) -> tuple[dict, list] | None:
        with self._open() as db:
            found = self._content(db, self._select(db, chat_id, ["m.guid = ?"], [message_id], 1))
        return found[0] if found and chat_id else None

    def file_path(self, file) -> Path | None:
        """Only a regular file inside Messages' attachments folder; None also when not downloaded."""
        folder = self.path.parent
        name = (file["filename"] or "").removeprefix("~/Library/Messages/")
        try:
            path = (folder / name).resolve(strict=True)
            return path if path.is_file() and path.is_relative_to((folder / "Attachments").resolve()) else None
        except (OSError, ValueError):
            return None

    def newest_row(self) -> int:
        with self._open() as db:
            return db.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0]

    def own_message(self, chat_id, text, after) -> dict | None:
        """The owner's message of this text (white space aside) stored after row ``after``, a sent one preferred:
        ``{id, sent_at, state}`` with state ``sent``, ``failed`` or ``sending``."""
        with self._open() as db:
            chat, best = self._chats(db).get(chat_id), None
            if chat is None:
                return None
            for row in db.execute(
                    f"SELECT m.guid, {_SECONDS} AS sent_at, m.error, m.is_sent, message_text(m.text, m.attributedBody) AS text "
                    "FROM message m JOIN chat_message_join j ON j.message_id = m.ROWID WHERE m.ROWID > ? AND m.is_from_me = 1 "
                    f"AND j.chat_id {_LISTED} ORDER BY m.ROWID", (after, json.dumps(chat["rows"]))):
                if row["text"].split() == text.split():
                    state = "failed" if row["error"] else "sent" if row["is_sent"] else "sending"
                    best = {"id": row["guid"], "sent_at": row["sent_at"], "state": state}
                    if state == "sent":
                        break
        return best
