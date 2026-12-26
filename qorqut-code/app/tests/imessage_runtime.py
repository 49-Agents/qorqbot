"""A made-up Messages database, and a store with the real Signoff path and the iMessage tools over it, for test_imessage_*.py.

``ChatDb`` writes a database with the tables of macOS's own ``chat.db`` that are read. Every person and message is invented:
no test opens the real database, and ``Env.sent`` stands in for the Messages app."""
import base64
from functools import partial
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
from unittest import mock

EXTENSIONS = Path(__file__).resolve().parents[2] / "extensions"
sys.path[:0] = [str(Path(__file__).resolve().parent), str(EXTENSIONS / "imessage" / "code"), str(EXTENSIONS / "whatsapp" / "code")]

import no_real_clients  # noqa: E402,F401 - before every product import
from qorqut.instance_paths import InstancePaths  # noqa: E402
from qorqut_operations.background import BackgroundAuthority, ProgramRegistry  # noqa: E402
from qorqut_operations.background.service import JobControl  # noqa: E402
from qorqut_operations.contracts import InvocationOptions, PolicyDecision, new_id, plain  # noqa: E402
from qorqut_operations.storage.repositories import decode_row  # noqa: E402
from qorqut_system import private_files  # noqa: E402

from private_thread_runtime import Policy, build_runtime  # noqa: E402
from qorqut_imessage import PROGRAM, SEND, messages, sender, store  # noqa: E402
from qorqut_imessage.extension import send_policy  # noqa: E402
from qorqut_imessage.media import IMessageMediaOperations  # noqa: E402
from qorqut_imessage.operations import IMessageOperations  # noqa: E402
from qorqut_imessage.program import register_program  # noqa: E402

DANA, LEE, GROUP = "+15555550101", "lee@example.com", "chat100200300"
TEXT = "Dinner moved to 7:30, \"same place\" \\ `ok`\n🍵"
START = 1790000000          # Unix seconds of the first message
EPOCH = 978307200
# The text "Çay 🍵" as macOS archives it (NSAttributedString and NSMutableAttributedString).
ARCHIVED = tuple(base64.b64decode(value) for value in (
    "BAtzdHJlYW10eXBlZIHoA4QBQISEhBJOU0F0dHJpYnV0ZWRTdHJpbmcAhIQITlNPYmplY3QAhZKEhIQITlNTdHJpbmcBlIQBKwnDh2F5IPCfjbWGhAJpSQEG"
    "koSEhAxOU0RpY3Rpb25hcnkAlIQBaQCGhg==",
    "BAtzdHJlYW10eXBlZIHoA4QBQISEhBlOU011dGFibGVBdHRyaWJ1dGVkU3RyaW5nAISEEk5TQXR0cmlidXRlZFN0cmluZwCEhAhOU09iamVjdACFkoSEhA9O"
    "U011dGFibGVTdHJpbmcBhIQITlNTdHJpbmcBlYQBKwnDh2F5IPCfjbWGhAJpSQEGkoSEhAxOU0RpY3Rpb25hcnkAlYQBaQCGhg=="))
SCHEMA = """
CREATE TABLE handle (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, service TEXT NOT NULL);
CREATE TABLE chat (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, style INTEGER, chat_identifier TEXT,
  service_name TEXT, display_name TEXT);
CREATE TABLE message (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, text TEXT, attributedBody BLOB,
  handle_id INTEGER DEFAULT 0, date INTEGER, is_from_me INTEGER DEFAULT 0, is_sent INTEGER DEFAULT 0, error INTEGER DEFAULT 0,
  item_type INTEGER DEFAULT 0, associated_message_type INTEGER DEFAULT 0{edits});
CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT, uti TEXT, mime_type TEXT, transfer_name TEXT,
  total_bytes INTEGER DEFAULT 0);
CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER, message_date INTEGER DEFAULT 0, PRIMARY KEY (chat_id, message_id));
CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER, UNIQUE (chat_id, handle_id));
CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER, UNIQUE (message_id, attachment_id));
"""


def archived(text):
    """``text`` as an archived attributed string of any length."""
    raw = text.encode()
    size = bytes([len(raw)]) if len(raw) < 128 else (b"\x81" + len(raw).to_bytes(2, "little") if len(raw) < 32768
                                                    else b"\x82" + len(raw).to_bytes(4, "little"))
    head, _, _ = ARCHIVED[0].partition(b"\x84\x01+")
    return head + b"\x84\x01+" + size + raw + b"\x86\x84"


class ChatDb:
    def __init__(self, folder, *, edits=True):
        self.folder = Path(folder)
        (self.folder / "Attachments").mkdir(parents=True)
        self.path = self.folder / "chat.db"
        self.count = 0
        with sqlite3.connect(self.path) as db:
            db.executescript(SCHEMA.format(edits=", date_edited INTEGER DEFAULT 0, date_retracted INTEGER DEFAULT 0" if edits else ""))

    def run(self, statement, values=()):
        db = sqlite3.connect(self.path)
        try:
            with db:
                return db.execute(statement, values).lastrowid
        finally:
            db.close()

    def handle(self, identity):
        return self.run("INSERT INTO handle (id, service) VALUES (?, 'iMessage')", (identity,))

    def chat(self, identity, *people, name=None, service="iMessage", guid=None):
        group = identity.startswith("chat")
        row = self.run("INSERT INTO chat (guid, style, chat_identifier, service_name, display_name) VALUES (?, ?, ?, ?, ?)",
                       (guid or f"{service};{'+' if group else '-'};{identity}", 43 if group else 45, identity, service, name))
        for person in people or (() if group else (identity,)):
            self.run("INSERT INTO chat_handle_join VALUES (?, ?)", (row, self.handle(person)))
        return row

    def message(self, chat, text=None, *, sender=None, at=None, **columns):
        """One message; from the owner unless ``sender`` names who wrote it. Returns its guid."""
        self.count += 1
        guid = columns.pop("guid", f"MESSAGE-{self.count}")
        seconds = START + self.count * 60 if at is None else at
        date = columns.pop("date", (seconds - EPOCH) * 10**9)
        values = {"guid": guid, "text": text, "date": date, "is_from_me": int(sender is None), "is_sent": int(sender is None),
                  "handle_id": self.handle(sender) if sender else 0, **columns}
        row = self.run(f"INSERT INTO message ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
        self.run("INSERT INTO chat_message_join VALUES (?, ?, ?)", (chat, row, date))
        return guid

    def file(self, guid, name, mime, data=b"data", *, uti="public.data", filename=None):
        if data is not None and filename is None:
            (self.folder / "Attachments" / name).write_bytes(data)
        row = self.run("INSERT INTO attachment (filename, uti, mime_type, transfer_name, total_bytes) VALUES (?, ?, ?, ?, ?)",
                       (filename or f"~/Library/Messages/Attachments/{name}", uti, mime, name, len(data or b"")))
        self.run("INSERT INTO message_attachment_join SELECT ROWID, ? FROM message WHERE guid = ?", (row, guid))


def on(test, family="mac"):
    """Run the test as if on this system; the tests themselves run on any."""
    for module in (messages, sender):
        patch = mock.patch.object(module, "platform", NS(family=lambda: family))
        patch.start()
        test.addCleanup(patch.stop)


def made_up(test, **options):
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    return ChatDb(Path(folder.name).resolve() / "Messages", **options)


class HeldPolicy(Policy):
    """The fixture's policy with the real ``imessage_send`` rule and the proposer's own context."""
    granted = True

    def __init__(self, runtime):
        self.runtime = runtime

    def resolve(self, ctx, descriptor, targets, uow):
        if descriptor.name != SEND:
            return super().resolve(ctx, descriptor, targets, uow)
        role = "ordubashy" if ctx.principal_id == self.runtime.coordinator.principal_id else "session"
        decision = send_policy(SEND, {}, {SEND: "signoff"} if self.granted else {}, None, role_id=role, scope="global", resolve=None)
        return PolicyDecision(decision.mode, "test", {"global_capability": descriptor.global_capability})

    def context_for(self, principal_id, **kwargs):
        if principal_id == self.runtime.coordinator.principal_id:
            return self.runtime.coordinator
        return super().context_for(principal_id, **kwargs)


class Env:
    """The owner, the Ordubashy iMessage is turned on for (``coordinator``), a worker, and one chat with Dana, one with Lee and
    a group. ``sent`` lists what reached the stand-in for Messages, which stores the message as Messages would unless
    ``outcome`` says otherwise: a dict of the stored row's columns, None for nothing stored, or an error to raise."""

    def __init__(self, test, *, connected=True):
        on(test)
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "instance"
        private_files.make_private_directory(self.root / "operations", parents=True)
        self.rt = rt = build_runtime(Path(folder.name).resolve())
        test.addCleanup(rt.database.close)
        rt.paths = InstancePaths(self.root, {})
        rt.application.policy = self.policy = HeldPolicy(rt)
        rt.programs = ProgramRegistry()
        self.db = made_up(test)
        self.dana, self.lee = self.db.chat(DANA), self.db.chat(LEE)
        self.group = self.db.chat(GROUP, DANA, LEE, name="Book club")
        self.db.message(self.dana, "Are we still on?", sender=DANA)
        self.operations = IMessageOperations(rt.application, rt.paths, rt.programs,
                                             reader=partial(messages.Messages, self.db.path)).register(rt.application.registry)
        self.media = IMessageMediaOperations(rt, self.operations).register(rt.application.registry)
        self.program = register_program(rt.programs, self.operations)
        self.program.send, self.program.settle = self.deliver, 0
        self.sent, self.outcome = [], {}
        self.coordinator, self.owner, self.worker = rt.coordinator, rt.owner, rt.worker
        with rt.database.transaction() as uow:
            BackgroundAuthority(rt.database, rt.programs).register_workers(uow)
        if connected:
            store.save(self.root, self.coordinator.principal_id)

    def deliver(self, chat_guid, text):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        self.sent.append((chat_guid, text))
        if self.outcome is not None:
            chat = {f"iMessage;-;{DANA}": self.dana, f"iMessage;-;{LEE}": self.lee, f"iMessage;+;{GROUP}": self.group}[chat_guid]
            self.db.message(chat, None, attributedBody=archived(text), **self.outcome)
        return True

    def rule(self, chat_id, mode):
        store.save_rules(self.root, [{"chat_id": chat_id, "aliases": [], "mode": mode, "name": chat_id}])

    # -- calls ---------------------------------------------------------------------------------------------------------
    def invoke(self, name, args, ctx=None):
        return self.rt.application.invoke(ctx or self.coordinator, name, args, InvocationOptions(idempotency_key=new_id()))

    def ok(self, name, args):
        result = self.invoke(name, args)
        assert result.status == "ok", plain(result.error) if result.error else result.status
        return plain(result.data)

    def refused(self, name, args, ctx=None):
        result = self.invoke(name, args, ctx)
        assert result.error, result.status
        return plain(result.error)

    # -- the Signoff path ----------------------------------------------------------------------------------------------
    def propose(self, chat_id=DANA, text=TEXT):
        result = self.invoke(SEND, {"chat_id": chat_id, "text": text})
        assert result.status == "signoff_required", (result.status, plain(result.error) if result.error else None)
        return self.signoff(result.signoff["id"])

    def row(self, table, identity):
        with self.rt.database.read() as uow:
            return decode_row(uow.connection.execute(f"SELECT * FROM {table} WHERE id=?", (identity,)).fetchone())

    def signoff(self, identity):
        return self.row("signoffs", identity)

    def binding(self, row):
        return dict(proposal_revision=row["proposal_revision"], payload_hash=row["payload_hash"],
                    expected_status_revision=row["status_revision"], idempotency_key=new_id())

    def review(self, row, decision, ctx=None):
        return self.rt.signoffs.review(ctx or self.owner, row["id"], decision=decision, **self.binding(row))

    def approve(self, row):
        result = self.review(row, "approve")
        assert result.status == "accepted", plain(result.error) if result.error else result.status
        self.rt.signoffs.run_one(row["id"])
        row = self.signoff(row["id"])
        assert row["state"] == "applied", row["error_json"]
        return self.row("jobs", row["apply_result_json"]["data"]["job_id"])

    def jobs(self):
        with self.rt.database.read() as uow:
            return [decode_row(row) for row in uow.connection.execute("SELECT * FROM jobs WHERE kind=?", (PROGRAM,))]

    def run(self, job, attempts=1, **changed):
        service = NS(database=self.rt.database, app=self.rt.application, _stop=threading.Event())
        control = JobControl(service, {**self.row("jobs", job["id"]), "attempts": attempts}, time.monotonic() + 100)
        return (self.program.recover if attempts > 1 else self.program.run)(control, {**control.job["arguments_json"], **changed})


def unreadable(test, path):
    """Take the read permission away, as macOS does without Full Disk Access; root can read anyway, so skip there."""
    if not hasattr(os, "geteuid") or os.geteuid() == 0:
        test.skipTest("this user reads every file")
    path.chmod(0)
    test.addCleanup(path.chmod, 0o600)
