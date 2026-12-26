"""Shared fakes for the Gmail tool tests (no test here contacts Google, Fastmail or any network).

``FakeEngine`` stands in for ``qorqut.mail_engine.client.Engine`` (lane C): canned answers by method and path, every call
recorded. ``FakeHost`` is the ``google`` extension's side of the interface (``connections()``, ``engine()``, ``agent_id()``).
``runtime`` builds the real store, program registry, background authority and operation registry around the real ``Gmail``
hooks, so a proposal is built, queued and applied the way the host does it.
"""
from pathlib import Path
from types import SimpleNamespace
import hashlib
import json

import sys
from pathlib import Path as _Path

# The Google extension is a built-in folder beside the host (qorqut-code/extensions/google, its code under code/); it is not
# installed in the test environment.
sys.path.insert(0, str(_Path(__file__).resolve().parents[2] / "extensions" / "google" / "code"))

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

from qorqut_google.gmail import Gmail

ACCOUNT = "g0123456789abcdef"
ADDRESS = "owner@example.com"
CONNECTION = {"email": ADDRESS, "account_id": ACCOUNT, "connected_at": "2026-11-29T10:00:00Z"}
ACTIONS = ["message_update", "folder_create", "folder_update", "folder_delete", "create_draft", "update_draft", "send"]
IDENTITY = {"id": "me", "name": "Owner", "email": ADDRESS, "replyTo": None, "bcc": None}
CAPABILITIES = {"account_id": ACCOUNT, "capabilities": [], "account_capabilities": [], "actions": ACTIONS,
                "folders": [{"id": "INBOX", "name": "INBOX", "role": "inbox"}, {"id": "ARCHIVE", "name": "Archive", "role": "archive"}],
                "folder_state": "f1", "identities": [IDENTITY]}


def message(identifier="m1", **fields):
    return {"id": identifier, "conversationId": "t1", "subject": "Booking", "from": {"emailAddress": {"address": "sender@example.net", "name": "S"}},
            "toRecipients": [{"emailAddress": {"address": ADDRESS, "name": ""}}], "bodyTruncated": False,
            "body": {"contentType": "Text", "content": "Table for two"}, "attachments": [], "isRead": False,
            "internetMessageId": "<abc@example.net>", **fields}


class FakeEngine:
    """Canned answers keyed by ``(method, path)``: a dict, an exception to raise, or a callable ``(params, json) -> dict``."""

    def __init__(self, routes=None, binary=None):
        self.routes, self.binary, self.calls = dict(routes or {}), binary, []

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

    def posts(self):
        return [call for call in self.calls if call[0] == "POST"]


class FakeHost:
    def __init__(self, engine=None, connection=CONNECTION, agent=None):
        self.engine_ = engine if engine is not None else FakeEngine()
        self.connection_, self.agent, self.further = connection, agent, []

    def connections(self):
        return tuple(dict(item) for item in (self.connection_, *self.further) if item is not None)

    def engine(self):
        return self.engine_

    def agent_id(self):
        return self.agent


def path(suffix):
    return f"/accounts/{ACCOUNT}/{suffix}"


def digest_of(body):
    """What the engine computes over the body it received."""
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def runtime(root: Path, host):
    """A real store and registries with the Gmail hooks registered; the owner and the program workers exist."""
    database = Database(root / "operations.sqlite", assembly=host_assembly(ChangeFeed())).initialize_target()
    programs, registry = ProgramRegistry(), OperationRegistry()
    holder = SimpleNamespace(database=database, programs=programs, registry=registry, resolver=None,
                             application=SimpleNamespace(current_context=lambda ctx, uow: ctx),
                             paths=InstancePaths(root, {}), domains=None,
                             extension_private=lambda extension_id: PrivateFolder(root, extension_id))
    hooks = Gmail(host)
    hooks.register(holder)
    programs.freeze()
    authority = BackgroundAuthority(database, programs)
    owner, agent = new_id(), new_id()
    with database.transaction() as uow:
        uow.repository("principals").insert({"id": owner, "kind": "human", "display_name": "owner"})
        uow.repository("principals").insert({"id": agent, "kind": "agent", "display_name": "agent"})
        uow.repository("installation").insert({"id": "service", "installation_id": new_id(), "owner_principal_id": owner})
        authority.register_workers(uow)
    holder.owner, holder.agent, holder.hooks, holder.authority = owner, agent, hooks, authority
    return holder


def bare(host):
    """The hooks registered on empty registries and no store, for tests that never touch the database."""
    programs = ProgramRegistry()
    holder = SimpleNamespace(database=None, programs=programs, registry=OperationRegistry(), application=SimpleNamespace(), resolver=None)
    holder.hooks = Gmail(host)
    holder.hooks.register(holder)
    return holder


def agent_context(capabilities=("manage_gmail",), agent=None):
    return InvocationContext(Principal(agent or new_id(), "agent"), global_capabilities=frozenset(capabilities))
