"""Reads the Messages app's own database, ``~/Library/Messages/chat.db``, strictly read-only.

``Messages.read`` answers the same requests in the same shape as WhatsApp's connector (``qorqut_whatsapp.reader``), so the
paging, search, preview and privacy code of ``whatsapp_read`` serves ``imessage_read`` unchanged. Nothing here marks a
message read, writes to the database or keeps a copy of it.

A conversation's id is its phone number, email address or group id. Messages keeps one row per service for it (iMessage,
SMS, RCS) and has changed how it names those rows between macOS versions, so they are read as the one chat they are, and a
chat the owner hid stays hidden whichever row a message arrives in.

macOS lets a program read this file only with Full Disk Access; without it every read answers ``NEEDS_ACCESS``."""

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

_EPOCH = 978307200                          # 2001-01-01, where the times in the database start
_GROUP = 43                                 # chat.style of a group conversation
_FILTERED = re.compile(r"\([a-z_]+\)$")     # Messages marks a filtered text's chat this way: "+15551230001(smsft)"
# Nanoseconds since 2001; whole seconds in rows an old macOS wrote.
_SECONDS = f"(CASE WHEN m.date > 1000000000000 THEN m.date / 1000000000 ELSE m.date END + {_EPOCH})"
# The files of a message, without the data of link previews and apps, which Messages also stores as attachments.
_FILES = ("FROM message_attachment_join f JOIN attachment a ON a.ROWID = f.attachment_id "
          "WHERE COALESCE(a.transfer_name, '') NOT LIKE '%.pluginPayloadAttachment'")
_KIND = ("CASE WHEN m.associated_message_type BETWEEN 2000 AND 3999 THEN 'reaction' ELSE COALESCE("
         f"(SELECT file_kind(a.mime_type, a.uti) {_FILES} AND f.message_id = m.ROWID ORDER BY a.ROWID LIMIT 1), 'text') END")


def default_path() -> Path:
    return Path.home() / "Library" / "Messages" / "chat.db"


def text_of(text, body) -> str:
    """A message's words. Current macOS often leaves ``text`` empty and keeps them only in ``attributedBody``, an archived
    attributed string: its first string, after the marker, is the whole text. The mark that stands for a file is dropped."""
    if not text and body:
        text = _archived(bytes(body))
    return (text or "").replace("\ufffc", "")


def _archived(body: bytes) -> str:
    _, marker, rest = body.partition(b"\x84\x01+")
    if not marker or not rest:
        return ""
    # The length: one byte, or 0x81 and two bytes, or 0x82 and four bytes, the low byte first.
    width = {0x81: 2, 0x82: 4}.get(rest[0], 0)
    size = int.from_bytes(rest[1:1 + width], "little") if width else rest[0]
    return rest[1 + width:1 + width + size].decode("utf-8", "replace")


def file_kind(mime, uti) -> str:
    kind = (mime or "").partition("/")[0]
    if kind in ("image", "video", "audio"):
        return kind
    return "audio" if "audio" in (uti or "") else "document"


def _cursor(seconds, identity) -> str:
    raw = json.dumps({"Activity": seconds, "ID": identity}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


def _decoded(cursor, *names) -> tuple:
    try:
        key = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        found = tuple(key[name] for name in names)
        if type(found[0]) is int and all(isinstance(item, str) for item in found[1:]):
            return found
    except (ValueError, KeyError, TypeError):
        pass
    raise DomainError("validation_error", BOUNDS)


class Messages:
    """The database at ``path``, read under the owner's privacy ``rules`` (``privacy.py``): a hidden chat is not there at
    all, and a send-only chat is listed without a time and its messages are never read."""

    def __init__(self, path=None, rules=()):
        self.path = Path(path) if path is not None else default_path()
        self._hidden, self._silent = rule_ids(rules, (HIDDEN,)), rule_ids(rules, PRIVATE_MODES)
        self._send_only = rule_ids(rules, (SEND_ONLY,))
        self._known = None

    # -- the database ------------------------------------------------------------------------------------------------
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
        try:
            with self.path.open("rb"):
                return DomainError("operation_unavailable", UNREADABLE, retryable=True)
        except FileNotFoundError:
            return DomainError("operation_unavailable", NO_MESSAGES)
        except PermissionError:
            return DomainError("operation_unavailable", NEEDS_ACCESS)
        except OSError:
            return DomainError("operation_unavailable", UNREADABLE, retryable=True)

    def check(self) -> None:
        """Raise the reason why Messages cannot be read, if there is one."""
        with self._open() as db:
            db.execute("SELECT 1 FROM message LIMIT 1").fetchone()

    def _chats(self, db) -> dict:
        """Every conversation by its id, hidden ones included; the callers leave out what the owner made private."""
        if self._known is not None:
            return self._known
        members, found = {}, {}
        for row in db.execute("SELECT j.chat_id, h.id FROM chat_handle_join j JOIN handle h ON h.ROWID = j.handle_id "
                              "ORDER BY j.ROWID"):
            members.setdefault(row[0], []).append(row[1])
        rows = db.execute("SELECT c.ROWID AS row, c.guid, c.chat_identifier, c.display_name, c.service_name, c.style, COALESCE("
                          "(SELECT MAX(message_date) FROM chat_message_join WHERE chat_id = c.ROWID), 0) AS date FROM chat c")
        for row in sorted(rows, key=lambda row: (row["date"], row["row"])):      # the newest row names the chat
            identity = _FILTERED.sub("", row["chat_identifier"] or "")
            if not identity:
                continue
            chat = found.setdefault(identity, {"id": identity, "rows": [], "last": 0})
            seconds = row["date"] // 10**9 if row["date"] > 10**12 else row["date"]
            chat["rows"].append(row["row"])
            people = members.get(row["row"], [])
            chat.update(guid=row["guid"], service=row["service_name"] or "", is_group=row["style"] == _GROUP,
                        members=people, last=seconds + _EPOCH if seconds else 0,
                        name=row["display_name"] or (_group_name(people) if row["style"] == _GROUP else identity))
        self._known = found
        return found

    def chat(self, chat_id) -> dict | None:
        """One conversation the owner may send to (``id, guid, service, is_group, members, name, send_only``), or None when
        it is unknown or hidden."""
        with self._open() as db:
            chat = self._chats(db).get(chat_id)
        return None if chat is None or chat_id in self._hidden else {**chat, "send_only": chat_id in self._send_only}

    # -- the read requests -------------------------------------------------------------------------------------------------
    def read(self, args: dict) -> dict:
        request = check_arguments(args)
        with self._open() as db:
            return self._READS[request["action"]](self, db, request)

    def _status(self, db, request):
        newest, count = db.execute("SELECT COALESCE(MAX(ROWID), 0), COUNT(*) FROM message").fetchone()
        return {"connected": True, "read_only_tools": True, "sending_enabled": True, "sending_mode": "owner_approval",
                "sending_note": SENDING_NOTE, "history_complete": False, "coverage": COVERAGE,
                "high_water_cursor": newest, "indexed_messages": count}

    def _chats_page(self, db, request):
        query, since, limit = request["query"].casefold(), request.get("since", 0), request["limit"]
        rows = []
        for chat in self._chats(db).values():
            sealed = chat["id"] in self._send_only
            last = 0 if sealed else chat["last"]
            if (chat["id"] in self._hidden or last < since
                    or query not in chat["name"].casefold() and query not in chat["id"].casefold()):
                continue
            rows.append({"id": chat["id"], "name": chat["name"], "last_message_at": last, "aliases": [],
                         "is_group": chat["is_group"], "service": chat["service"], **({"send_only": True} if sealed else {})})
        rows.sort(key=lambda chat: (chat["last_message_at"], chat["id"]), reverse=True)
        if request["after_chat"]:
            after = _decoded(request["after_chat"], "Activity", "ID")
            rows = [chat for chat in rows if (chat["last_message_at"], chat["id"]) < after]
        page = {"chats": rows[:limit]}
        if len(rows) > limit:
            page["next_after"] = _cursor(rows[limit - 1]["last_message_at"], rows[limit - 1]["id"])
        return page

    def _select(self, db, chat_id, where, values, limit, order="sent_at DESC, chat_id DESC, id DESC"):
        """``(message row, chat id)`` of the readable messages that match, without their content."""
        chats = [chat for identity, chat in self._chats(db).items()
                 if identity not in self._silent and chat_id in ("", identity)]
        places = json.dumps([[row, chat["id"]] for chat in chats for row in chat["rows"]])
        found = db.execute(
            "WITH place AS (SELECT json_extract(value, '$[0]') AS row, json_extract(value, '$[1]') AS id FROM json_each(?)) "
            f"SELECT DISTINCT m.ROWID AS row, place.id AS chat_id, {_SECONDS} AS sent_at, m.guid AS id "
            "FROM place JOIN chat_message_join j ON j.chat_id = place.row JOIN message m ON m.ROWID = j.message_id "
            f"WHERE m.item_type = 0{''.join(' AND ' + item for item in where)} ORDER BY {order} LIMIT ?",
            (places, *values, limit))
        return [(row["row"], row["chat_id"]) for row in found]

    @staticmethod
    def _edits(db) -> str:
        """The columns that tell an edited or unsent message; Messages has them since macOS 13."""
        columns = {row["name"] for row in db.execute("PRAGMA table_info(message)")}
        return ", ".join(f"m.{name}" if name in columns else f"0 AS {name}" for name in ("date_edited", "date_retracted"))

    def _content(self, db, found) -> list:
        """The found messages in the same order, each as ``(message, files)``."""
        wanted = json.dumps([row for row, _ in found])
        rows = {row["row"]: row for row in db.execute(
            f"SELECT m.ROWID AS row, m.guid, {_SECONDS} AS sent_at, m.is_from_me, m.error, {_KIND} AS kind, h.id AS sender, "
            f"message_text(m.text, m.attributedBody) AS text, {self._edits(db)} "
            "FROM message m LEFT JOIN handle h ON h.ROWID = m.handle_id WHERE m.ROWID IN (SELECT value FROM json_each(?))", (wanted,))}
        files = {}
        for item in db.execute("SELECT f.message_id, a.filename, a.transfer_name, a.mime_type, a.uti, a.total_bytes "
                               f"{_FILES} AND f.message_id IN (SELECT value FROM json_each(?)) ORDER BY a.ROWID", (wanted,)):
            files.setdefault(item["message_id"], []).append(dict(item))
        result = []
        for number, chat_id in found:
            row, held = rows[number], files.get(number, [])
            # An unsent message keeps its row and loses its words.
            gone = bool(row["date_retracted"] or row["date_edited"] and not row["text"] and not held)
            kind = "unsupported" if row["kind"] == "text" and not row["text"].strip() else row["kind"]
            message = {"chat_id": chat_id, "id": row["guid"], "sender": "" if row["is_from_me"] else row["sender"] or "",
                       "sender_name": "", "from_me": bool(row["is_from_me"]), "sent_at": row["sent_at"],
                       "kind": "deleted" if gone else kind, "text": "" if gone else row["text"],
                       "state": "deleted" if gone else "active", "edited": bool(row["date_edited"]) and not gone,
                       "source": "messages"}
            if row["is_from_me"] and row["error"]:
                message["not_delivered"] = True
            if len(held) > 1 and not gone:
                message["more_files"] = [f"{row['guid']}/{place}" for place in range(2, len(held) + 1)]
            result.append((message, [] if gone else held))
        return result

    def _messages(self, db, request):
        where, values, limit = [], [], request["limit"]
        if request["query"]:
            where.append("instr(lower(message_text(m.text, m.attributedBody)), lower(?)) > 0")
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
        """New messages in the order this Mac stored them. The cursor is the database's own row number, so an edit or an
        unsend of a message already passed is not told again."""
        limit = request["limit"]
        found = self._select(db, "", ["m.ROWID > ?"], [request["after"]], limit + 1, order="m.ROWID, place.id")
        changes = [{"cursor": row, "recorded_at": message["sent_at"], "message": message}
                   for (row, _), (message, _) in zip(found, self._content(db, found[:limit]))]
        return {"changes": changes, "next_after": changes[-1]["cursor"] if changes else request["after"],
                "has_more": len(found) > limit}

    def _sent(self, db, request):
        where, values = ["m.is_from_me = 1", "m.error = 0", "sent_at >= ?"], [request.get("since", 0)]
        for name, condition in (("query", "instr(lower(message_text(m.text, m.attributedBody)), lower(?)) > 0"),
                                ("kind", f"{_KIND} = ?"), ("message_id", "m.guid = ?")):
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
                item.update(file_name=files[0]["transfer_name"], size=files[0]["total_bytes"], mime_type=files[0]["mime_type"],
                            can_open=self.file_path(files[0]) is not None)
            messages.append(item)
        return {"messages": messages}

    _READS = {"status": _status, "chats": _chats_page, "messages": _messages, "changes": _changes, "sent": _sent}

    # -- files ---------------------------------------------------------------------------------------------------------
    def files(self, chat_id, message_id) -> tuple[dict, list] | None:
        """One readable message and its files, or None when there is no such message for an agent."""
        with self._open() as db:
            found = self._content(db, self._select(db, chat_id, ["m.guid = ?"], [message_id], 1))
        return found[0] if found and chat_id else None

    def file_path(self, file) -> Path | None:
        """Where a file is on this Mac: a regular file in Messages' own attachments folder, or None (not downloaded)."""
        folder = self.path.parent
        name = re.sub(r"^~/Library/Messages/", "", file["filename"] or "")
        try:
            path = (folder / name).resolve(strict=True)
            return path if path.is_file() and path.is_relative_to((folder / "Attachments").resolve()) else None
        except (OSError, ValueError):
            return None

    # -- what sending needs ----------------------------------------------------------------------------------------------
    def newest_row(self) -> int:
        with self._open() as db:
            return db.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0]

    def own_message(self, chat_id, text, after) -> dict | None:
        """The owner's own message with exactly this text in this chat, stored after row ``after``: ``{id, sent_at, state}``
        with the state ``sent``, ``failed`` or ``sending``. Differences in white space do not count. A sent one is preferred."""
        with self._open() as db:
            chat, best = self._chats(db).get(chat_id), None
            if chat is None:
                return None
            for row in db.execute(
                    f"SELECT m.guid, {_SECONDS} AS sent_at, m.error, m.is_sent, message_text(m.text, m.attributedBody) AS text "
                    "FROM message m JOIN chat_message_join j ON j.message_id = m.ROWID WHERE m.ROWID > ? AND m.is_from_me = 1 "
                    "AND j.chat_id IN (SELECT value FROM json_each(?)) ORDER BY m.ROWID", (after, json.dumps(chat["rows"]))):
                if row["text"].split() != text.split():
                    continue
                state = "failed" if row["error"] else "sent" if row["is_sent"] else "sending"
                best = {"id": row["guid"], "sent_at": row["sent_at"], "state": state}
                if state == "sent":
                    break
        return best


def _group_name(people) -> str:
    return "Group: " + ", ".join(people[:3]) + (", …" if len(people) > 3 else "") if people else "Unnamed group"
