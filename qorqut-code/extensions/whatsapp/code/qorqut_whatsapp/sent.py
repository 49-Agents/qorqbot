"""Recorded sources of accepted WhatsApp file sends, private to the extension."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from types import SimpleNamespace

from qorqut.outbound_files.sources import FileSources
from qorqut_operations.contracts import DomainError, plain

from . import binding
from .file_operations import Outbox


def _path(paths):
    return binding.private_path(paths.instance_root) / "sent-files.sqlite3"


def record(paths, receipt, chat_id, file, source):
    binding.make_private(paths.instance_root)
    path = _path(paths)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS sent_files (
            message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sha256 TEXT NOT NULL,
            size INTEGER NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, mime TEXT NOT NULL,
            source TEXT NOT NULL, sent_at INTEGER NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO sent_files VALUES (?,?,?,?,?,?,?,?,?)",
                   (receipt["message_id"], chat_id, file["sha256"], file["size"], file["name"],
                    file["kind"], file["mime"], json.dumps(plain(source)), receipt["sent_at"]))


def enrich(operations, ctx, uow, answer, rules, socket):
    path = _path(operations.paths)
    rows = []
    if path.is_file():
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute("SELECT * FROM sent_files")]
    by_id = {(r["chat_id"], r["message_id"]): r for r in rows}
    sources = FileSources(SimpleNamespace(application=operations.app, paths=operations.paths, domains=operations.domains))
    from . import privacy
    silent = privacy.rule_ids(rules, privacy.PRIVATE_MODES)
    for message in answer.get("messages", []):
        if message.get("kind") not in ("image", "video", "audio", "document"):
            continue
        row = by_id.get((message["chat_id"], message["id"]))
        for field in ("file_name", "size", "mime_type"):
            message.setdefault(field, None)
        message["source"] = None
        if row:
            source = json.loads(row["source"])
            message.update(source=source, sha256=row["sha256"], file_name=message.get("file_name") or row["name"],
                           size=message.get("size") or row["size"], mime_type=message.get("mime_type") or row["mime"])
            exists = None
            if source.get("type") == "workspace":
                try:
                    authorized = sources.authorize(ctx, source, uow)
                    with sources.open_source(authorized) as opened:
                        exists = opened.size == row["size"] and hashlib.file_digest(opened.stream, "sha256").hexdigest() == row["sha256"]
                        opened.assert_unchanged()
                except (DomainError, OSError):
                    exists = False
            message["source_exists"] = exists
            message["outbox_copy"] = Outbox(operations.paths).verify(row["sha256"], row["size"])
        else:
            message["source_note"] = "sent before source tracking or not sent with whatsapp_send_file"
            message["source_exists"] = None
            message["outbox_copy"] = bool(message.get("sha256") and message.get("size") and
                                          Outbox(operations.paths).verify(message["sha256"], message["size"]))
        digest = message.get("sha256")
        copies = [c for c in message.get("copies", []) if c.get("chat_id") not in silent]
        if row and digest:
            native = operations.reader_factory(socket).read({"action": "sent", "sha256": digest, "limit": 20})
            for item in privacy.filter_read("sent", native, rules).get("messages", []):
                if (item.get("chat_id"), item.get("id")) != (message["chat_id"], message["id"]):
                    copies.append({"chat_id": item["chat_id"], "message_id": item["id"], "can_open": item.get("can_open", False)})
        unique = {}
        for copy in copies:
            key = (copy["chat_id"], copy["message_id"])
            if key not in unique or copy.get("can_open"):
                unique[key] = copy
        copies = list(unique.values())
        seen = set(unique)
        for other in rows:
            key = (other["chat_id"], other["message_id"])
            if digest and other["sha256"] == digest and key != (message["chat_id"], message["id"]) and key not in seen and key[0] not in silent:
                candidate = operations.reader_factory(socket).read({"action": "sent", "chat_id": key[0],
                                                                    "message_id": key[1], "limit": 1})
                visible = privacy.filter_read("sent", candidate, rules).get("messages", [])
                if any(item.get("chat_id") == key[0] and item.get("id") == key[1] for item in visible):
                    copies.append({"chat_id": key[0], "message_id": key[1], "can_open": visible[0].get("can_open", False)})
                    seen.add(key)
        copies.sort(key=lambda copy: not copy.get("can_open", False))
        message["copies"] = [{"chat_id": c["chat_id"], "message_id": c["message_id"]} for c in copies[:3]]
    return answer
