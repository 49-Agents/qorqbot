"""A store with the real Signoff path and the Slack tools installed, for test_slack_reads.py and test_slack_send.py.

``Env`` gives the owner, the bound Ordubashy (``env.coordinator``), a general worker, a second Ordubashy that is not bound,
the saved connection record and a fake Slack client; nothing contacts Slack."""
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "slack" / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import no_real_clients  # noqa: E402,F401 - before every product import
from qorqut_operations.background import BackgroundAuthority, ProgramRegistry  # noqa: E402
from qorqut_operations.background.service import JobControl  # noqa: E402
from qorqut_operations.contracts import (DomainError, InvocationContext, InvocationOptions, PolicyDecision, Principal,  # noqa: E402
                                         new_id, plain)
from qorqut_operations.storage.repositories import decode_row  # noqa: E402

from private_thread_runtime import Policy, build_runtime  # noqa: E402
from qorqut_slack import store  # noqa: E402
from qorqut_slack.operations import OPERATION, SlackSendOperations, policy  # noqa: E402
from qorqut_slack.program import register_program  # noqa: E402
from qorqut_slack.reads import SlackReads  # noqa: E402

USER_TOKEN, APP_TOKEN = "xoxp-SECRET-USER-TOKEN", "xapp-1-SECRET-APP-TOKEN"
TEXT = "Quarterly numbers are attached; please confirm by Friday"
RECORD = {"team_id": "T1", "team_name": "Acme", "user_id": "U1", "user_name": "owner", "agent_id": "",
          "app_token": APP_TOKEN, "user_token": USER_TOKEN, "connected_at": "2026-11-29T10:00:00+00:00"}


class FakeSlack:
    """The ``Slack`` client's methods over shared state ``world`` (a dict); every call is logged in ``world["calls"]``."""

    def __init__(self, token, world):
        self.token, self.world = token, world

    def _enter(self, name, *args):
        self.world["calls"].append((name, args))
        failure = self.world["failures"].get(name)
        if failure:
            if isinstance(failure, list):
                failure = failure.pop(0) if failure else None
            if failure:
                raise failure

    def auth_test(self):
        self._enter("auth_test")
        return dict(self.world["identity"])

    def info(self, channel_id):
        self._enter("info", channel_id)
        if channel_id not in self.world["conversations"]:
            raise DomainError("not_found", "Slack could not find that conversation or person")
        return dict(self.world["conversations"][channel_id])

    def user(self, user_id):
        self._enter("user", user_id)
        name = self.world["users"].get(user_id)
        if name is None:
            raise DomainError("not_found", "Slack could not find that conversation or person")
        return {"id": user_id, "name": name, "bot": False}

    def open_dm(self, user_id):
        self._enter("open_dm", user_id)
        return {"conversation_id": "D" + user_id[1:]}

    def post(self, channel_id, text, thread_ts=None):
        self._enter("post", channel_id, text, thread_ts)
        self.world["posted"].append((channel_id, text, thread_ts))
        return {"conversation_id": channel_id, "ts": "1800000000.000100"}

    def history(self, channel_id, *, limit, oldest=None, latest=None, thread_ts=None):
        self._enter("history", channel_id, oldest, thread_ts)
        return {"messages": list(self.world["history"]), "has_more": False}


def world():
    return {"calls": [], "failures": {}, "posted": [], "history": [], "identity": {"team_id": "T1", "team_name": "Acme",
            "user_id": "U1", "user_name": "owner"},
            "conversations": {"C100": {"id": "C100", "name": "finance", "kind": "channel", "is_member": True, "user_id": None},
                              "D200": {"id": "D200", "name": None, "kind": "im", "is_member": True, "user_id": "U0DANA"}},
            "users": {"U1": "Owner", "U0DANA": "Dana"}}


class HeldPolicy(Policy):
    """The fixture's policy with the real ``slack_send`` rule (owner grant present) and the proposer's own context."""

    def __init__(self, runtime, granted=True):
        self.runtime, self.granted = runtime, granted

    def resolve(self, ctx, descriptor, targets, uow):
        if descriptor.name == OPERATION:
            role = "ordubashy" if ctx.principal_id in self.runtime.ordubashi else "global-worker"
            overrides = {OPERATION: "signoff"} if self.granted else {}
            decision = policy(OPERATION, {}, overrides, self.runtime.application.registry, role_id=role, scope="global",
                              resolve=None)
            return PolicyDecision(decision.mode, "test", {"global_capability": descriptor.global_capability})
        return super().resolve(ctx, descriptor, targets, uow)

    def context_for(self, principal_id, **kwargs):
        for ctx in (self.runtime.coordinator, self.runtime.other):
            if principal_id == ctx.principal_id:
                return ctx
        return super().context_for(principal_id, **kwargs)


class Env:
    def __init__(self, test, *, connected=True, factory=None, workers=True):
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.rt = rt = build_runtime(self.root)
        test.addCleanup(rt.database.close)
        rt.paths.instance_root = self.root
        self.world = world()
        self.factory = factory or (lambda token: FakeSlack(token, self.world))
        # A second Ordubashy that is not the one the connection was made for.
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
        rt.application.policy = self.policy = HeldPolicy(rt)
        rt.programs = ProgramRegistry()
        self.operations = SlackSendOperations(rt.application, rt.paths, rt.programs, client_factory=self.factory)
        self.operations.register(rt.application.registry)
        self.program = register_program(rt.programs, self.operations)
        self.reads = SlackReads(rt.application, rt.paths, client_factory=self.factory).register(rt.application.registry)
        self.authority = BackgroundAuthority(rt.database, rt.programs)
        self.coordinator, self.owner, self.worker = rt.coordinator, rt.owner, rt.worker
        if connected:
            self.connect()
        if workers:
            self.register_workers()

    def connect(self, **changes):
        store.save(self.root, {**RECORD, "agent_id": self.coordinator.principal_id, **changes})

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
        return plain(result.error)["code"] if result.status != "ok" else result.status

    def require(self, ctx):
        from qorqut_slack import access
        with self.rt.database.read() as uow:
            return access.require(self.rt.application, self.rt.paths, ctx, uow)

    def project_ctx(self):
        return replace(self.coordinator, project_id=new_id())

    def delegated_ctx(self):
        return replace(self.coordinator, delegation_binding_id=new_id(), delegation_assignment_id=new_id(), delegation_generation=1)

    # -- the Signoff path ----------------------------------------------------------------------------------------------
    def propose(self, **args):
        result = self.invoke(OPERATION, {"conversation_id": "C100", "text": TEXT, **args})
        assert result.status == "signoff_required", (result.status, plain(result.error) if result.error else None)
        return self.signoff(result.signoff["id"])

    def signoff(self, identity):
        with self.rt.database.read() as uow:
            return decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (identity,)).fetchone())

    def binding(self, row):
        return dict(proposal_revision=row["proposal_revision"], payload_hash=row["payload_hash"],
                    expected_status_revision=row["status_revision"], idempotency_key=new_id())

    def approve(self, row):
        result = self.rt.signoffs.review(self.owner, row["id"], decision="approve", **self.binding(row))
        assert result.status == "accepted", plain(result.error) if result.error else result.status
        self.rt.signoffs.run_one(row["id"])
        row = self.signoff(row["id"])
        assert row["state"] == "applied", row["error_json"]
        return self.job(row["apply_result_json"]["data"]["job_id"])

    def jobs(self, kind="slack.send"):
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
