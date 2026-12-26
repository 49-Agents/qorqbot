"""Shared fakes for the Fastmail tests (no test here contacts Fastmail, the email engine or any network).

``FakeEngine`` stands in for ``qorqut.mail_engine.client.Engine``: canned answers by method and path, every call recorded, and
the three account calls Fastmail's set-up makes. ``FakeHost`` is the ``fastmail`` extension's side of the client's interface
(``connection()``, ``engine()``). ``FakeFastmail`` is Fastmail's JMAP session address as an ``httpx`` transport.
``runtime`` builds the real store, program registry, background authority and operation registry around the real
``FastmailOperations`` and program, so a proposal is built, queued and applied the way the host does it.
Every value is synthetic.
"""
from pathlib import Path
from types import SimpleNamespace
import hashlib
import json
import sys

import httpx

# The Fastmail extension is a built-in folder beside the host (qorqut-code/extensions/fastmail, its code under code/); it is not
# installed in the test environment, and an older installed copy of the package must not be the one these tests meet.
CODE = Path(__file__).resolve().parents[2] / "extensions" / "fastmail" / "code"
sys.path.insert(0, str(CODE))
for _name in [name for name in sys.modules if name.split(".")[0] == "qorqut_fastmail" and not getattr(sys.modules[name], "__file__", "").startswith(str(CODE))]:
    del sys.modules[_name]

from qorqut_operations.application import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.background.authority import BackgroundAuthority
from qorqut_operations.background.programs import ProgramRegistry
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, new_id
from qorqut_operations.storage.database import Database

from qorqut.composition.assembly import host_assembly
from qorqut.extension_private import PrivateFolder
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed

from qorqut_fastmail import operations, program, store
from qorqut_fastmail.client import FastmailClient

JMAP = "u1a2b3c4d"
ACCOUNT = store.registry_id(JMAP)
ADDRESS = "owner@example.com"
TOKEN = "fake-fastmail-token-0001-abcdefghijklmnop"
CONNECTION = {"address": ADDRESS, "jmap_account_id": JMAP, "account_id": ACCOUNT}
ACTIONS = ["message_update", "message_delete", "folder_create", "folder_update", "folder_delete", "create_draft", "update_draft",
           "send", "vacation_set"]
IDENTITY = {"id": "me", "name": "Owner", "email": ADDRESS, "replyTo": None, "bcc": None}
CAPABILITIES = {"account_id": ACCOUNT, "capabilities": [], "account_capabilities": [], "actions": ACTIONS,
                "folders": [{"id": "INBOX", "name": "Inbox", "role": "inbox"}], "folder_state": "f1", "identities": [IDENTITY]}
CORE, MAIL, SUBMISSION = "urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail", "urn:ietf:params:jmap:submission"


def session(**changes):
    """What Fastmail's JMAP session says for a token that reaches mail and sending."""
    value = {"username": ADDRESS, "capabilities": {CORE: {}, MAIL: {}, SUBMISSION: {}}, "primaryAccounts": {MAIL: JMAP},
             "accounts": {JMAP: {"name": ADDRESS, "isReadOnly": False, "accountCapabilities": {MAIL: {}, SUBMISSION: {}}}}}
    value.update(changes)
    return value


def message(identifier="m1", **fields):
    return {"id": identifier, "conversationId": "t1", "subject": "Booking", "from": {"emailAddress": {"address": "sender@example.net", "name": "S"}},
            "toRecipients": [{"emailAddress": {"address": ADDRESS, "name": ""}}], "bodyTruncated": False,
            "body": {"contentType": "Text", "content": "Table for two"}, "attachments": [], "isRead": False,
            "internetMessageId": "<abc@example.net>", **fields}


class FakeEngine:
    """Canned answers keyed by ``(method, path)``: a dict, an exception to raise, or a callable ``(params, json) -> dict``."""

    def __init__(self, routes=None, binary=None):
        self.routes, self.binary, self.calls = dict(routes or {}), binary, []
        self.put, self.deleted = [], []
        self.put_failure = self.delete_failure = None

    def request(self, method, path, *, params=None, json=None, timeout=30, binary=False):
        self.calls.append((method, path, params, json))
        if binary:
            if isinstance(self.binary, Exception):
                raise self.binary
            return self.binary
        answer = self.routes.get((method, path), DomainError("not_found", "no such route in the fake"))
        if callable(answer):
            answer = answer(params, json)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def put_account(self, record):
        if self.put_failure:
            raise self.put_failure
        self.put.append(dict(record))
        return {"account_id": record["account_id"], "state": "ready"}

    def delete_account(self, account_id):
        if self.delete_failure:
            raise self.delete_failure
        self.deleted.append(account_id)
        return True

    def posts(self):
        return [call for call in self.calls if call[0] == "POST"]


class FakeHost:
    """The extension's side of ``FastmailClient``."""

    def __init__(self, engine=None, connection=CONNECTION):
        self.engine_ = engine if engine is not None else FakeEngine()
        self.connection_ = connection

    def connection(self):
        return dict(self.connection_) if self.connection_ is not None else None

    def engine(self):
        return self.engine_


class FakeFastmail:
    """Fastmail's JMAP session address as an ``httpx`` transport. ``seen`` holds the authorization headers it was asked with."""

    def __init__(self, body=None, status=200):
        self.body, self.status, self.seen, self.unreachable = body if body is not None else session(), status, [], False

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request):
        if self.unreachable:
            raise httpx.ConnectError("down")
        self.seen.append((str(request.url), request.headers.get("authorization")))
        content = self.body if isinstance(self.body, (bytes, str)) else json.dumps(self.body)
        return httpx.Response(self.status, content=content)


def path(suffix):
    return f"/accounts/{ACCOUNT}/{suffix}"


def routes():
    return {("GET", path("metadata")): CAPABILITIES, ("GET", path("folders")): {"state": "f1", "folders": CAPABILITIES["folders"]},
            ("GET", path("identities")): {"identities": [IDENTITY]}, ("GET", path("messages")): {"ids": ["m1"], "position": 0, "total": 1},
            ("GET", path("messages/m1")): {"message": message("m1"), "expected_state": "s1"},
            ("GET", path("threads/t1")): {"id": "t1", "emailIds": ["m1"], "position": 0, "total": 1, "has_more": False}}


def digest_of(body):
    """What the engine computes over the body it received."""
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class Provider:
    """What ``FastmailOperations`` and the program ask of the extension: the engine client."""

    def __init__(self, host):
        self.host, self._client = host, FastmailClient(host)

    def client(self):
        return self._client


def runtime(root: Path, host):
    """A real store and registries with the Fastmail operations and program registered; the owner and the program workers exist."""
    database = Database(root / "operations.sqlite", assembly=host_assembly(ChangeFeed())).initialize_target()
    programs, registry = ProgramRegistry(), OperationRegistry()
    holder = SimpleNamespace(database=database, programs=programs, registry=registry, resolver=None,
                             application=SimpleNamespace(current_context=lambda ctx, uow: ctx),
                             paths=InstancePaths(root, {}), domains=None,
                             extension_private=lambda extension_id: PrivateFolder(root, extension_id))
    provider = Provider(host)
    holder.provider = provider
    holder.operations = operations.FastmailOperations(holder, provider)
    holder.operations.register(registry)
    holder.program = program.register(programs, provider)
    holder.application.fastmail = holder.operations
    programs.freeze()
    authority = BackgroundAuthority(database, programs)
    owner, agent = new_id(), new_id()
    with database.transaction() as uow:
        uow.repository("principals").insert({"id": owner, "kind": "human", "display_name": "owner"})
        uow.repository("principals").insert({"id": agent, "kind": "agent", "display_name": "agent"})
        uow.repository("installation").insert({"id": "service", "installation_id": new_id(), "owner_principal_id": owner})
        authority.register_workers(uow)
    holder.owner, holder.agent, holder.authority = owner, agent, authority
    return holder


def bare(host):
    """The operations registered on empty registries and no store, for tests that never touch the database."""
    programs = ProgramRegistry()
    holder = SimpleNamespace(database=None, programs=programs, registry=OperationRegistry(), application=SimpleNamespace(), resolver=None)
    holder.provider = Provider(host)
    holder.operations = operations.FastmailOperations(holder, holder.provider)
    holder.operations.register(holder.registry)
    holder.program = program.register(programs, holder.provider)
    return holder


def agent_context(capabilities=("manage_fastmail",), agent=None):
    return InvocationContext(Principal(agent or new_id(), "agent"), global_capabilities=frozenset(capabilities))
