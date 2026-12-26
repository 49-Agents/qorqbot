from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing

from qorqut_operations.contracts import DomainError, plain

from . import binding, privacy
from .file_operations import Outbox, file_sources


def _path(paths):
    return binding.private_path(paths.instance_root) / "sent-files.sqlite3"


def record(paths, receipt, chat_id, file, source):
    binding.make_private(paths.instance_root)
    path = _path(paths)
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS sent_files (
            message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sha256 TEXT NOT NULL,
            size INTEGER NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, mime TEXT NOT NULL,
            source TEXT NOT NULL, sent_at INTEGER NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO sent_files VALUES (?,?,?,?,?,?,?,?,?)",
                   (receipt["message_id"], chat_id, file["sha256"], file["size"], file["name"],
                    file["kind"], file["mime"], json.dumps(plain(source)), receipt["sent_at"]))


def _unchanged(sources, ctx, source, row, uow) -> bool:
    try:
        with sources.open_source(sources.authorize(ctx, source, uow)) as opened:
            same = (opened.size == row["size"]
                    and hashlib.file_digest(opened.stream, "sha256").hexdigest() == row["sha256"])
            opened.assert_unchanged()
        return same
    except (DomainError, OSError):
        return False


def enrich(operations, ctx, uow, answer, rules, socket):
    path = _path(operations.paths)
    rows = {}
    if path.is_file():
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = {(row["chat_id"], row["message_id"]): dict(row) for row in db.execute("SELECT * FROM sent_files")}
    sources, outbox = file_sources(operations), Outbox(operations.paths)
    silent = privacy.rule_ids(rules, privacy.PRIVATE_MODES)

    def visible(**request):
        found = operations.reader_factory(socket).read({"action": "sent", **request})
        return privacy.filter_read("sent", found, rules).get("messages", [])

    def copy_of(chat_id, message_id, item):
        return {"chat_id": chat_id, "message_id": message_id, "can_open": item.get("can_open", False)}

    for message in answer.get("messages", []):
        if message.get("kind") not in ("image", "video", "audio", "document"):
            continue
        own = message["chat_id"], message["id"]
        row = rows.get(own)
        for field in ("file_name", "size", "mime_type"):
            message.setdefault(field, None)
        message["source"] = None
        if row:
            source = json.loads(row["source"])
            message.update(source=source, sha256=row["sha256"], file_name=message.get("file_name") or row["name"],
                           size=message.get("size") or row["size"], mime_type=message.get("mime_type") or row["mime"])
            message["source_exists"] = (_unchanged(sources, ctx, source, row, uow)
                                        if source.get("type") == "workspace" else None)
            message["outbox_copy"] = outbox.verify(row["sha256"], row["size"])
        else:
            message["source_note"] = "sent before source tracking or not sent with whatsapp_send_file"
            message["source_exists"] = None
            message["outbox_copy"] = bool(message.get("sha256") and message.get("size")
                                          and outbox.verify(message["sha256"], message["size"]))
        digest = message.get("sha256")
        copies = [copy for copy in message.get("copies", []) if copy.get("chat_id") not in silent]
        if row and digest:
            copies += [copy_of(item["chat_id"], item["id"], item) for item in visible(sha256=digest, limit=20)
                       if (item.get("chat_id"), item.get("id")) != own]
        unique = {}
        for copy in copies:
            key = copy["chat_id"], copy["message_id"]
            if key not in unique or copy.get("can_open"):
                unique[key] = copy
        for key, other in rows.items():
            if digest and other["sha256"] == digest and key != own and key not in unique and key[0] not in silent:
                found = visible(chat_id=key[0], message_id=key[1], limit=1)
                if any((item.get("chat_id"), item.get("id")) == key for item in found):
                    unique[key] = copy_of(*key, found[0])
        ordered = sorted(unique.values(), key=lambda copy: not copy.get("can_open", False))
        message["copies"] = [{"chat_id": copy["chat_id"], "message_id": copy["message_id"]} for copy in ordered[:3]]
    return answer
