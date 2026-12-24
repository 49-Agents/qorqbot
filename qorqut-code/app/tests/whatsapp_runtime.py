"""Support for the WhatsApp tests: the extension's package, a private instance made the way WhatsApp leaves one, and a store
with the real Signoff path and the WhatsApp operations installed.

``put_package`` puts the folder's ``code/`` first on the import path (an interpreter may still hold a wheel of an older
release, which a start puts before a folder's code). ``Instance`` builds the files of an installation in the extension's
private folder and in the layout WhatsApp had before it was a contract folder (``old_layout``). ``Env`` gives the owner, the
bound Ordubashy, a general worker, a second Ordubashy that is not the bound one and a stand-in connector; nothing contacts
WhatsApp."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS

TESTS = Path(__file__).resolve().parent
FOLDER = TESTS.parents[1] / "extensions" / "whatsapp"
CODE = FOLDER / "code"
sys.path.insert(0, str(TESTS))


def put_package(case=None):
    """Make ``qorqut_whatsapp`` the folder's own package for this process; with ``case`` the path and modules are put back
    after the test."""
    path, modules = list(sys.path), {name: module for name, module in sys.modules.items()
                                     if name.split(".")[0] == "qorqut_whatsapp"}
    for name in modules:
        del sys.modules[name]
    sys.path[:] = [str(CODE), *(entry for entry in sys.path if entry != str(CODE))]
    import importlib
    importlib.invalidate_caches()
    if case is not None:
        def restore():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_whatsapp"]:
                del sys.modules[name]
            sys.modules.update(modules)
        case.addCleanup(restore)


put_package()

import no_real_clients  # noqa: E402,F401 - before every product import
from qorqut_operations.background import BackgroundAuthority, ProgramRegistry  # noqa: E402
from qorqut_operations.background.service import JobControl  # noqa: E402
from qorqut_operations.contracts import (DomainError, InvocationContext, InvocationOptions, PolicyDecision, Principal,  # noqa: E402
                                         new_id, plain)
from qorqut_operations.storage.repositories import decode_row  # noqa: E402
from qorqut_system import private_files  # noqa: E402

from private_thread_runtime import Policy, build_runtime  # noqa: E402
from qorqut_whatsapp import binding  # noqa: E402
from qorqut_whatsapp.client import media_fingerprint, payload_fingerprint, request_id_for_job  # noqa: E402
from qorqut_whatsapp.extension import policy, read_policy, register_program  # noqa: E402
from qorqut_whatsapp.file_operations import OPERATION as FILE_OPERATION  # noqa: E402
from qorqut_whatsapp.operations import OPERATION, READ, WhatsAppSendOperations  # noqa: E402

REF = "ab" * 32
FACTORY = "qorqut_whatsapp.extension:create"
CHAT = "15551230001@s.whatsapp.net"
TEXT = "Dinner at eight works for me."
SECRET = "9f" * 32


def digest_of(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()

# A stand-in for the helper program: the same command line, the same lock, the read socket and the managed-send socket, over
# the data folder's own message index. It records each start in the file named by WA_STANDIN_LOG and each message it sends in
# the index, which is how a test sees that a message was sent once. It contacts nothing.
STANDIN = r"""#!%(python)s
import fcntl, hashlib, hmac, http.server, json, os, socketserver, sqlite3, sys, threading, time

args = sys.argv[1:]
def option(name):
    return args[args.index(name) + 1] if name in args else None
if not args or args[0] != "serve":
    sys.stderr.write("usage: whatsapp-personal serve --data-dir PATH --socket PATH\n")
    sys.exit(1)
data, read_socket = option("--data-dir"), option("--socket")
managed_socket, secret_file = option("--managed-send-socket"), option("--managed-send-secret-file")
with open(os.environ["WA_STANDIN_LOG"], "a") as log:
    log.write(json.dumps({"pid": os.getpid(), "args": args[1:]}) + chr(10))
for name in args[1:]:
    if name.startswith("--") and name[2:] not in %(options)r:
        sys.stderr.write("flag provided but not defined: -" + name[2:] + chr(10))
        sys.exit(1)
if "--pair" in args:
    sys.exit(1)
lock = os.open(os.path.join(data, "reader.lock"), os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.stderr.write("another reader owns this data directory" + chr(10))
    sys.exit(1)
index = os.path.join(data, "messages.sqlite3")

def query(sql, *values):
    connection = sqlite3.connect(index)
    try:
        return connection.execute(sql, values).fetchall()
    finally:
        connection.close()

def write(sql, *values):
    connection = sqlite3.connect(index)
    try:
        connection.execute(sql, values)
        connection.commit()
    finally:
        connection.close()

def account():
    return query("SELECT value FROM metadata WHERE key='account_ref'")[0][0]

class Quiet(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def address_string(self):
        return "unix"

    def reply(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

class Reads(Quiet):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/status":
            count = query("SELECT COUNT(*) FROM messages")[0][0]
            return self.reply(200, {"connected": True, "indexed_messages": count, "sending_enabled": bool(managed_socket)})
        if path == "/messages":
            rows = query("SELECT chat_id, id, sender, from_me, sent_at, text FROM messages ORDER BY sent_at DESC, id DESC")
            return self.reply(200, {"messages": [{"chat_id": r[0], "id": r[1], "sender": r[2], "from_me": bool(r[3]),
                                                  "sent_at": r[4], "text": r[5]} for r in rows]})
        self.reply(404, {})

def fingerprint(chat, text):
    return hashlib.sha256(json.dumps([chat, text], separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()

class Managed(Quiet):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        secret = open(secret_file, "rb").read().strip()
        stamp = self.headers.get("X-Qorqut-Timestamp", "")
        mac = hmac.new(secret, digestmod=hashlib.sha256)
        for part in ("qorqut-whatsapp-managed/v1", "POST", self.path, stamp, hashlib.sha256(body).hexdigest()):
            mac.update(part.encode() + b"\n")
        if not hmac.compare_digest(mac.hexdigest(), self.headers.get("X-Qorqut-Signature", "")):
            return self.reply(401, {})
        ask = json.loads(body)
        if self.path == "/managed/account":
            return self.reply(200, {"account_ref": account(), "managed_send": True, "connected": True})
        if self.path == "/managed/chat":
            rows = query("SELECT name FROM chats WHERE id=?", ask["chat_id"])
            return self.reply(200, {"known": bool(rows), "name": rows[0][0] if rows else ""})
        if ask.get("account_ref") != account():
            return self.reply(409, {"sent": False})
        found = query("SELECT request_id, chat_id, fingerprint, message_id, state, sent_at FROM send_requests WHERE request_id=?", ask["request_id"])
        if self.path == "/managed/receipt":
            return self.reply(200, {"found": bool(found), **({"receipt": receipt(found[0])} if found else {})})
        if not found:
            number = query("SELECT COUNT(*) FROM send_requests")[0][0] + 1
            write("INSERT INTO send_requests VALUES (?, ?, ?, ?, 'accepted', 1800000000)", ask["request_id"],
                  fingerprint(ask["chat_id"], ask["text"]), ask["chat_id"], "SENT-%%d" %% number)
            found = query("SELECT request_id, chat_id, fingerprint, message_id, state, sent_at FROM send_requests WHERE request_id=?", ask["request_id"])
        self.reply(200, {"found": True, "receipt": receipt(found[0])})

def receipt(row):
    return {"request_id": row[0], "chat_id": row[1], "account_ref": account(), "fingerprint": row[2],
            "state": row[4], "message_id": row[3], "sent_at": row[5]}

class Stand(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

for path, handler in ((read_socket, Reads), (managed_socket, Managed)):
    if path:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        server = Stand(path, handler)
        os.chmod(path, 0o600)
        threading.Thread(target=server.serve_forever, daemon=True).start()
while True:
    time.sleep(0.2)
"""


def standin_helper(*, privacy=True) -> bytes:
    """``privacy=False`` is a helper from before the chat privacy rules: it ends over ``--privacy-file``, as over every option it
    does not know."""
    options = ("data-dir", "socket", "managed-send-socket", "managed-send-secret-file", "pair", "pair-only")
    return (STANDIN % {"python": sys.executable, "options": options + (("privacy-file",) if privacy else ())}).encode()


class Instance:
    """The files of one installation, in a temporary folder with a short path (a Unix socket path is limited).

    ``new_layout`` writes what the extension reads now; ``old_layout`` writes the files where WhatsApp kept them before it
    was a contract folder: ``config/whatsapp-personal.json``, ``private/whatsapp-personal-send.key``,
    ``private/whatsapp-setup.json`` and ``private/whatsapp/``."""

    def __init__(self, case, root=None):
        if root is None:
            folder = tempfile.TemporaryDirectory(prefix="wa")
            case.addCleanup(folder.cleanup)
            root = Path(folder.name).resolve() / "i"
        self.root = Path(root)
        private_files.make_private_directory(self.root, parents=True)
        self.agent = new_id()
        self.helper_payload = b"#!/bin/sh\n# knows --privacy-file\nexit 0\n"

    # -- the helper's copy and the binding ---------------------------------------------------------------------------
    def helper_copy(self, payload=None) -> tuple[Path, str]:
        """The helper's own copy in the installation, as ``install_reader`` makes it; answers its path and digest."""
        payload = self.helper_payload if payload is None else payload
        sha = digest_of(payload)
        path = self.root / "runtime" / "connectors" / binding.NAME / sha[:40] / binding.NAME
        private_files.make_private_directory(path.parent, parents=True)
        path.write_bytes(payload)
        path.chmod(0o700)
        return path, sha

    def binding_value(self, *, version=2, secret_file=None, ref=REF, sockets=None) -> dict:
        path, sha = self.helper_copy()
        read = (sockets or self.root / "run" / "wa") / "read.sock"
        value = {"version": version, "agent_id": self.agent, "binary": str(path), "sha256": sha, "socket": str(read)}
        if version == 2:
            value["managed_send"] = {"socket": str(read.parent / "send.sock"),
                                     "secret_file": str(secret_file or binding.send_secret_path(self.root)),
                                     "account_ref": ref}
        return value

    @staticmethod
    def put(path: Path, data: bytes, mode=0o600) -> Path:
        private_files.make_private_directory(path.parent, parents=True)
        path.write_bytes(data)
        path.chmod(mode)
        return path

    # -- the data folder: session, index ------------------------------------------------------------------------------
    @staticmethod
    def session(data: Path, *, linked=True):
        private_files.make_private_directory(data, parents=True)
        with closing(sqlite3.connect(data / "session.sqlite3")) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS whatsmeow_device (jid TEXT PRIMARY KEY)")
            if linked:
                connection.execute("INSERT OR IGNORE INTO whatsmeow_device VALUES ('device')")
            connection.commit()
        (data / "session.sqlite3").chmod(0o600)

    @staticmethod
    def index(data: Path, *, ref=REF, messages=((CHAT, "M1", "Hello there"),)):
        """The helper's message index as the stand-in helper reads it: the account, the messages, the send receipts."""
        private_files.make_private_directory(data, parents=True)
        with closing(sqlite3.connect(data / "messages.sqlite3")) as connection:
            connection.executescript(
                "CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT);"
                "CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY, name TEXT);"
                "CREATE TABLE IF NOT EXISTS messages(chat_id TEXT, id TEXT, sender TEXT, from_me INTEGER, sent_at INTEGER, "
                "text TEXT, PRIMARY KEY(chat_id, id));"
                "CREATE TABLE IF NOT EXISTS send_requests(request_id TEXT PRIMARY KEY, fingerprint TEXT, chat_id TEXT, "
                "message_id TEXT UNIQUE, state TEXT, sent_at INTEGER);")
            connection.execute("INSERT OR REPLACE INTO metadata VALUES ('account_ref', ?)", (ref,))
            connection.execute("INSERT OR IGNORE INTO chats VALUES (?, 'Dana')", (CHAT,))
            for chat, identity, text in messages:
                connection.execute("INSERT OR IGNORE INTO messages VALUES (?, ?, 'Dana', 0, 1800000000, ?)",
                                   (chat, identity, text))
            connection.commit()
        (data / "messages.sqlite3").chmod(0o600)

    # -- the two layouts -----------------------------------------------------------------------------------------------
    def new_layout(self, *, version=2, linked=True, marker=False):
        folder = binding.make_private(self.root)
        value = self.binding_value(version=version)
        self.put(binding.root_binding(self.root), (json.dumps(value, indent=2) + "\n").encode())
        if version == 2:
            self.put(binding.send_secret_path(self.root), SECRET.encode())
        if marker:
            self.put(binding.setup_marker_path(self.root), (json.dumps({"version": 1, "agent_id": self.agent}) + "\n").encode())
        self.session(binding.data_path(self.root), linked=linked)
        self.index(binding.data_path(self.root))
        return folder

    def old_layout(self, *, version=2, linked=True, marker=False, selection=True):
        key = self.root / "private" / "whatsapp-personal-send.key"
        value = self.binding_value(version=version, secret_file=key)
        self.put(self.root / "config" / "whatsapp-personal.json", (json.dumps(value, indent=2) + "\n").encode())
        if version == 2:
            self.put(key, SECRET.encode())
        if marker:
            self.put(self.root / "private" / "whatsapp-setup.json",
                     (json.dumps({"version": 1, "agent_id": self.agent}) + "\n").encode())
        data = self.root / "private" / "whatsapp"
        self.session(data, linked=linked)
        self.index(data)
        self.put(data / "reader.lock", b"")
        private_files.make_private_directory(data / "tmp")
        if selection:
            self.put(self.root / "config" / "extensions.json", (json.dumps({"extensions": [
                {"factory": "qorqut_google_calendar.extension:create", "config": {}},
                {"factory": FACTORY, "config": {}}]}, indent=2) + "\n").encode())

    def mode(self, path) -> int:
        return stat.S_IMODE(os.lstat(path).st_mode)

    def tree(self, folder: Path) -> dict:
        """Every file and folder below ``folder``: its mode and, for a file, its digest."""
        found = {}
        for path in sorted(folder.rglob("*")):
            kind = "dir" if path.is_dir() else digest_of(path.read_bytes())
            found[path.relative_to(folder).as_posix()] = (self.mode(path), kind)
        return found


# -- a stand-in connector in memory, for the Signoff path --------------------------------------------------------------------
class Connector:
    """The managed-send client and the read client of a connector, over one shared state ``world`` (a dict). Every call is
    logged in ``world["calls"]``; a request id that was already sent gets its first receipt again and sends nothing."""

    def __init__(self, world, config):
        self.world, self.config = world, config

    def _enter(self, name, *args):
        self.world["calls"].append((name, args))
        failure = self.world["failures"].get(name)
        if failure:
            if isinstance(failure, list):
                failure = failure.pop(0) if failure else None
            if failure:
                raise failure

    def account(self):
        self._enter("account")
        return {"account_ref": self.world["ref"], "connected": self.world["connected"]}

    def chat(self, chat_id):
        self._enter("chat", chat_id)
        name = self.world["chats"].get(chat_id)
        return {"known": name is not None, "name": name or ""}

    def send(self, request_id, chat_id, text, account_ref):
        self._enter("send", request_id)
        known = self.world["receipts"].get(request_id)
        if known is None:
            self.world["sent"].append((chat_id, text))
            known = {"request_id": request_id, "chat_id": chat_id, "account_ref": account_ref, "state": "accepted",
                     "fingerprint": payload_fingerprint(chat_id, text), "message_id": "MSG" + str(len(self.world["sent"])),
                     "sent_at": 1800000000}
            self.world["receipts"][request_id] = known
        return dict(known)

    def send_media(self, request_id, chat_id, kind, sha256, filename, mime, caption, account_ref):
        self._enter("send_media", request_id)
        known = self.world["receipts"].get(request_id)
        if known is None:
            self.world["media"].append((chat_id, kind, sha256, filename, mime, caption))
            known = {"request_id": request_id, "chat_id": chat_id, "account_ref": account_ref, "state": "accepted",
                     "fingerprint": media_fingerprint(chat_id, kind, sha256, filename, mime, caption),
                     "message_id": "MEDIA" + str(len(self.world["media"])), "sent_at": 1800000000}
            self.world["receipts"][request_id] = known
        return dict(known)

    def receipt(self, request_id, account_ref):
        self._enter("receipt", request_id)
        known = self.world["receipts"].get(request_id)
        return dict(known) if known else None


def world():
    return {"calls": [], "failures": {}, "sent": [], "media": [], "receipts": {}, "ref": REF, "connected": True,
            "chats": {CHAT: "Dana"}, "reads": []}


class Reader:
    """The read client of the connector: records what it was asked and answers a fixed object."""

    def __init__(self, world, socket):
        self.world, self.socket = world, socket

    def read(self, args):
        self.world["reads"].append((self.socket, dict(args)))
        return {"echo": dict(args)}


class HeldPolicy(Policy):
    """The fixture's policy with the extension's own rules (the owner's grant present or not) and the proposer's context."""

    def __init__(self, runtime, granted=True):
        self.runtime, self.granted = runtime, granted

    def resolve(self, ctx, descriptor, targets, uow):
        role = "ordubashy" if ctx.principal_id in self.runtime.ordubashi else "global-worker"
        if descriptor.name in (OPERATION, FILE_OPERATION):
            overrides = {descriptor.name: "signoff"} if self.granted else {}
            decision = policy(descriptor.name, {}, overrides, self.runtime.application.registry, role_id=role,
                              scope="global", resolve=None)
            return PolicyDecision(decision.mode, "test", {"global_capability": descriptor.global_capability})
        if descriptor.name == READ:
            decision = read_policy(READ, {}, {}, self.runtime.application.registry, role_id=role, scope="global",
                                   resolve=None)
            if decision is not None:
                return PolicyDecision(decision.mode, "test", {"global_capability": descriptor.global_capability})
        return super().resolve(ctx, descriptor, targets, uow)

    def context_for(self, principal_id, **kwargs):
        for ctx in (self.runtime.coordinator, self.runtime.other):
            if principal_id == ctx.principal_id:
                return ctx
        return super().context_for(principal_id, **kwargs)


class Env:
    def __init__(self, test, *, linked=True, workers=True, version=2, granted=True):
        self.instance = Instance(test)
        self.root = self.instance.root
        self.rt = rt = build_runtime(self.root.parent)
        test.addCleanup(rt.database.close)
        rt.paths.instance_root = self.root
        self.world = world()
        self.instance.agent = rt.coordinator.principal_id
        # A second Ordubashy that is not the one the phone was linked for.
        other = new_id()
        with rt.database.transaction() as uow:
            uow.repository("principals").insert({"id": other, "kind": "agent", "display_name": "other"})
            uow.repository("agent_profiles", project_id=None).insert({"agent_id": other, "principal_id": other, "name": "other",
                "workspace": str(self.root / "other"), "status": "active", "profile_json": {"name": "other", "status": "active",
                "role": {"id": "ordubashy"}, "runtime": "claude-code", "scope": {"kind": "ecosystem",
                "global_capabilities": ["read_global_context"]}}})
        rt.other = InvocationContext(Principal(other, "agent"), source="mcp", profile_revision=1,
                                     global_capabilities={"read_global_context"})
        rt.ordubashi = {rt.coordinator.principal_id, other}
        rt.application.policy = self.policy = HeldPolicy(rt, granted)
        rt.programs = ProgramRegistry()
        self.operations = WhatsAppSendOperations(
            rt.application, rt.paths, rt.programs, client_factory=lambda config: Connector(self.world, config),
            reader_factory=lambda socket: Reader(self.world, socket))
        self.operations.register(rt.application.registry)
        self.program = register_program(rt.programs, self.operations)
        self.authority = BackgroundAuthority(rt.database, rt.programs)
        self.coordinator, self.owner, self.worker = rt.coordinator, rt.owner, rt.worker
        if linked:
            self.instance.new_layout(version=version)
        if workers:
            self.register_workers()

    def register_workers(self):
        with self.rt.database.transaction() as uow:
            self.authority.register_workers(uow)

    # -- calls ---------------------------------------------------------------------------------------------------------
    def invoke(self, name, args, ctx=None):
        return self.rt.application.invoke(ctx or self.coordinator, name, args, InvocationOptions(idempotency_key=new_id()))

    def ok(self, name, args, ctx=None):
        result = self.invoke(name, args, ctx)
        assert result.status == "ok", plain(result.error) if result.error else result.status
        return plain(result.data)

    def code(self, name, args, ctx=None):
        result = self.invoke(name, args, ctx)
        return plain(result.error)["code"] if result.status not in ("ok", "signoff_required") else result.status

    def access(self, ctx):
        with self.rt.database.read() as uow:
            return self.operations._access(ctx, uow)

    # -- the Signoff path ----------------------------------------------------------------------------------------------
    def propose(self, **args):
        result = self.invoke(OPERATION, {"chat_id": CHAT, "text": TEXT, **args})
        assert result.status == "signoff_required", (result.status, plain(result.error) if result.error else None)
        return self.signoff(result.signoff["id"])

    def signoff(self, identity):
        with self.rt.database.read() as uow:
            return decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (identity,)).fetchone())

    def binding_of(self, row):
        return dict(proposal_revision=row["proposal_revision"], payload_hash=row["payload_hash"],
                    expected_status_revision=row["status_revision"], idempotency_key=new_id())

    def approve(self, row):
        result = self.rt.signoffs.review(self.owner, row["id"], decision="approve", **self.binding_of(row))
        assert result.status == "accepted", plain(result.error) if result.error else result.status
        self.rt.signoffs.run_one(row["id"])
        row = self.signoff(row["id"])
        assert row["state"] == "applied", row["error_json"]
        return self.job(row["apply_result_json"]["data"]["job_id"])

    def jobs(self, kind="whatsapp.send"):
        with self.rt.database.read() as uow:
            return [decode_row(r) for r in uow.connection.execute("SELECT * FROM jobs WHERE kind=?", (kind,))]

    def job(self, identity):
        with self.rt.database.read() as uow:
            return decode_row(uow.connection.execute("SELECT * FROM jobs WHERE id=?", (identity,)).fetchone())

    def control(self, job, attempts=1):
        service = NS(database=self.rt.database, app=self.rt.application, _stop=threading.Event())
        return JobControl(service, {**self.job(job["id"]), "attempts": attempts}, time.monotonic() + 100)

    def run(self, job, attempts=1):
        control = self.control(job, attempts)
        method = self.program.recover if attempts > 1 else self.program.run
        return method(control, control.job["arguments_json"])


def request_id(job) -> str:
    return request_id_for_job(job["id"])
