"""A safe start after a restore, on a real seeded installation with a stand-in outside operation and made-up messages.

No service is started and no client runs."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import

from qorqut.native_chat import store as chat
from qorqut.native_chat.contracts import InputRequest
from qorqut.storage import safe_start
from qorqut.storage.maintenance_gate import FULL_RESTORE_MESSAGE
from qorqut_operations.application.plans import PlanBuilder, apply_records
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.background import Program, ProgramResult
from qorqut_operations.contracts import InvocationOptions, PolicyDecision, Principal, new_id, plain, utc_now
from qorqut_operations.storage.repositories import decode_row

from installed_instance import own_built_ins

REPOSITORY = Path(__file__).resolve().parents[3]
PROGRAM = "standin.call"
OUTSIDE = "standin_send"
INSIDE = "tags_create"
NOTHING = {"type": "object", "properties": {}, "additionalProperties": False}
DATE = "2026-12-01"
TEXT = "Stopped by the restore of 2026-12-01. It may already be done. Check, then propose it again."
PAST = "2020-01-01T00:00:00.000000Z"
# Every operation that can be approved and is not on the inside list. A new operation belongs to one of the two.
KNOWN_OUTSIDE = {
    "calendar_event_invite", "expert_message_send", "extensions_install", "extensions_remove", "fastmail_forward",
    "fastmail_reply", "fastmail_send", "google_gmail_forward", "google_gmail_reply", "google_gmail_send",
    "google_setup_start", "imessage_send", "sessions_type_save", "slack_send", "whatsapp_send", "whatsapp_send_file",
}
# What a second call must leave as it is.
KEPT = ("signoffs", "jobs", "signoff_notes", "native_session_owners", "native_inputs", "telegram_owner_inputs",
        "telegram_cleanup_jobs", "telegram_outbox")


def one(runtime, table, key):
    with runtime.database.read() as uow:
        return decode_row(uow.connection.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone())


def insert(connection, table, **values):
    connection.execute(f"INSERT INTO {table}({','.join(values)}) VALUES({','.join('?' * len(values))})", tuple(values.values()))


def assembled(paths):
    from qorqut.service.runtime import build_runtime
    return build_runtime(paths.component("app").parent.parent, paths=paths, make_tables=True)    # the service's start


def close(runtime):
    runtime.domains.shared_context.close()
    runtime.database.close()


class SafeStartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from instance_template import seeded_instance
        own_built_ins(cls.addClassCleanup)
        folder = tempfile.TemporaryDirectory(prefix="safe-start-")
        cls.addClassCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"], check=True,
                                capture_output=True, text=True).stdout.strip()
        cls.paths, cls.seeded = seeded_instance(root / "instance", root / "export", repository=REPOSITORY, commit=commit)
        config = cls.paths.instance_root / "config/extensions.json"
        config.write_text('{"extensions": []}\n')
        os.chmod(config, 0o600)
        close(assembled(cls.paths))     # makes the extensions' tables
        cls.prepare()
        cls.first = safe_start.settle(cls.paths, DATE)
        cls.after = cls.contents()
        cls.second = safe_start.settle(cls.paths, DATE)

    @classmethod
    def owner(cls):
        from qorqut.bootstrap.initialize import owner_context
        return owner_context(cls.seeded["owner_principal_id"])

    @classmethod
    def stand_in(cls, runtime):
        """The stand-in outside operation, and a policy that asks the owner for it and for the inside one."""
        app = runtime.application
        runtime.programs.register(Program(PROGRAM, 1, NOTHING, lambda control, args: ProgramResult(),
                                          scope_kinds=("global",), global_capabilities=("read_global_context",)))
        runtime.programs.bind_authority(runtime.authority)

        def prepare(ctx, args, options, uow):
            builder = PlanBuilder(ctx, OUTSIDE, plain(args), "Stand-in send", namespace="global",
                                  affected_scope={"kind": "global"})
            runtime.programs.prepare_job(builder, uow, PROGRAM, {})
            return builder.build()

        def apply(ctx, plan, uow):
            apply_records(ctx, plan, uow)
            return {"job_id": plan.changes[0].resource.resource_id}

        app.registry.register(OperationDescriptor(
            OUTSIDE, NOTHING, effect_kind="compound", supports_signoff=True, scope_kinds={"global"},
            resolve_namespace=lambda ctx, args: "global", global_capability="read_global_context",
            signoff_category="internal_change", description="Stand-in send.", prepare=prepare, apply=apply))
        real = app.policy.resolve

        def resolve(ctx, descriptor, targets, uow):
            if descriptor.name in (OUTSIDE, INSIDE) and ctx.agent_id is not None:
                return PolicyDecision("signoff", "test", {"global_capability": descriptor.global_capability})
            return real(ctx, descriptor, targets, uow)

        app.policy.resolve = resolve
        with runtime.database.transaction() as uow:
            runtime.authority.register_workers(uow)

    @classmethod
    def propose(cls, runtime, operation, arguments, *, approve=True):
        app = runtime.application
        agent = runtime.resolver.runtime_context(Principal(cls.seeded["coordinator_id"], "agent"))
        proposed = app.invoke(agent, operation, arguments, InvocationOptions(idempotency_key=new_id()))
        assert proposed.status == "signoff_required", plain(proposed.error)
        row = one(runtime, "signoffs", proposed.signoff["id"])
        if approve:
            reviewed = app.signoffs.review(cls.owner(), row["id"], decision="approve",
                proposal_revision=row["proposal_revision"], payload_hash=row["payload_hash"],
                expected_status_revision=row["status_revision"], idempotency_key=new_id())
            assert reviewed.status == "accepted", plain(reviewed.error)
        return row["id"]

    @classmethod
    def queue(cls, runtime):
        """An approved outside action that was applied: its job waits."""
        signoff = cls.propose(runtime, OUTSIDE, {})
        runtime.application.signoffs.run_one(signoff)
        row = one(runtime, "signoffs", signoff)
        assert row["state"] == "applied", row["error_json"]
        return signoff, row["apply_result_json"]["data"]["job_id"]

    @classmethod
    def prepare(cls):
        runtime = assembled(cls.paths)
        try:
            with runtime.owned_preparation():
                cls.stand_in(runtime)
                cls.queued = cls.queue(runtime)
                cls.started = cls.queue(runtime)
                cls.approved = cls.propose(runtime, OUTSIDE, {})
                cls.inside = cls.propose(runtime, INSIDE, {"label": "restored"})
                cls.waiting = cls.propose(runtime, OUTSIDE, {}, approve=False)
                with runtime.database.transaction() as uow:
                    jobs = uow.repository("jobs", project_id=None)
                    job = jobs.get(cls.started[1], required=True)
                    jobs.update(job["id"], {"result_json": {"dispatch_intent": {"at": PAST}}},
                                expected_revision=job["revision"])
                    cls.messages(uow.connection)
                    uow.repository("maintenance_state").insert(
                        {"id": "service", "state": "closed", "message": FULL_RESTORE_MESSAGE})
        finally:
            close(runtime)

    @classmethod
    def messages(cls, connection):
        """A waiting Chat message and waiting Telegram messages of the owner to an agent that is on; a schedule and a
        reminder that are due."""
        agent, owner, now = cls.seeded["coordinator_id"], cls.seeded["owner_principal_id"], utc_now()
        insert(connection, "native_sessions", id="old-session", agent_id=agent, provider="claude", conversation_id="old",
               generation=1, transport="managed", process_pid=1, process_started="0", observed_at=now, verified_at=now,
               ended_at=now)
        insert(connection, "native_session_owners", agent_id=agent, consumer_id="old", binding_json='{"old": true}',
               generation=1, desired_state="running")
        chat.insert_input(connection, {"id": "old-session"},
                          InputRequest(agent, "chat", "old-chat", "An old message", wait=True, principal_id=owner),
                          "0" * 64, state="waiting")
        common = dict(occurred_at=PAST, created_at=PAST, updated_at=PAST, chat_name="ordubashy", chat_id=1)
        insert(connection, "telegram_messages", id="prompt", direction="outbound", purpose="blocking_input", body="Secret?",
               request_key="key", input_mode="secret", request_state="answered", request_closed_at=PAST, **common)
        insert(connection, "telegram_messages", id="plain", direction="inbound", purpose="owner", body="An old message", **common)
        insert(connection, "telegram_messages", id="secret", direction="inbound", purpose="owner", body_redacted=1,
               sensitive=1, reply_to_id="prompt", **common)
        for message, extra in (("plain", {}), ("secret", {"sensitive": 1, "spool_id": "s" * 32, "expires_at": now})):
            insert(connection, "telegram_owner_inputs", id=message, purpose="owner_message", correlation_id=message,
                   message_id=message, agent_id=agent, owner_principal_id=owner, config_generation=1,
                   binding_fingerprint="a" * 64, target_fingerprint="b" * 64, state="queued", created_at=PAST,
                   updated_at=PAST, **extra)
        insert(connection, "schedules", id="schedule", scope="global", name="standin/flow",
               created_by=owner, created_at=PAST, updated_by=owner, updated_at=PAST,
               when_json='{"cron":"0 9 * * 1","kind":"cron","timezone":"UTC"}',
               action_kind="session",
               action_ref_json='{"arguments":{},"title":"flow","type":"general","workflow":"standin/flow"}',
               status="active")
        insert(connection, "reminders", id="reminder", creator_id=owner, authority_principal_id=owner, recipient_id=owner,
               text="Due", due_at=PAST, created_at=PAST)
        insert(connection, "schedules", id="reminder", scope="global", name="Due", created_by=owner, created_at=PAST,
               updated_by=owner, updated_at=PAST, when_json='{"kind":"once","at":"2020-01-01T00:00:00Z","timezone":"UTC"}',
               next_at=PAST, action_kind="message", action_ref_json='{"reminder_id":"reminder","target":"owner"}', status="active")

    @classmethod
    def contents(cls):
        with safe_start._assembled(cls.paths) as runtime, runtime.database.read() as uow:
            return {table: [tuple(row) for row in uow.connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in KEPT}

    def setUp(self):
        self.runtime = assembled(self.paths)
        self.addCleanup(close, self.runtime)

    def rows(self, query, *parameters):
        with self.runtime.database.read() as uow:
            return [tuple(row) for row in uow.connection.execute(query, parameters)]

    def test_outside_actions_that_had_not_started_are_ended(self):
        job = one(self.runtime, "jobs", self.queued[1])
        self.assertEqual((job["state"], job["error_json"]["message"]), ("cancelled", TEXT))
        self.assertEqual(one(self.runtime, "signoffs", self.queued[0])["execution_json"]["state"], "canceled")
        notes = self.rows("SELECT body FROM signoff_notes WHERE signoff_id=?", self.queued[0])
        self.assertEqual(len(notes), 1)
        self.assertIn(TEXT, notes[0][0])
        approval = one(self.runtime, "signoffs", self.approved)
        self.assertEqual((approval["state"], approval["error_json"]["message"]), ("failed", TEXT))

    def test_inside_started_and_waiting_are_not_touched(self):
        self.assertEqual(one(self.runtime, "signoffs", self.inside)["state"], "approved")
        self.assertEqual(one(self.runtime, "jobs", self.started[1])["state"], "queued")
        self.assertEqual(one(self.runtime, "signoffs", self.waiting)["state"], "pending")

    def test_facts(self):
        names = [row[0] for row in self.rows(
            "SELECT p.display_name FROM agent_profiles a JOIN principals p ON p.id=a.agent_id "
            "WHERE a.agent_id NOT IN (?,?) ORDER BY p.display_name",
            self.seeded["coordinator_id"], self.seeded["agents"]["learning-applier"])]     # not offered: Testing mode is off
        self.assertEqual(self.first, {"stopped_actions": 2, "waiting_approvals": 1, "active_schedules": 2,
                                      "due_reminders": 1, "agents_without_record": names})

    def test_a_second_call_changes_nothing(self):
        self.assertEqual(self.second, self.first)
        self.assertEqual(self.contents(), self.after)

    def test_old_messages_leave_the_agent_off_and_stay_readable(self):
        agent = self.seeded["coordinator_id"]
        opener = self.runtime.native_chat.opener
        self.assertEqual(opener.desired(agent), "stopped")
        self.assertFalse(opener.wakeable(agent))        # so neither does the note of a stopped action
        self.assertEqual(self.rows("SELECT state,body FROM native_inputs"), [("undelivered", "An old message")])
        self.assertEqual(self.rows("SELECT id,state,error_code FROM telegram_owner_inputs ORDER BY id"),
                         [("plain", "cancelled", "restored"), ("secret", "cancelled", "restored")])
        self.assertEqual(self.rows("SELECT body FROM telegram_messages WHERE id='plain'"), [("An old message",)])
        self.assertEqual(self.rows("SELECT message_id,reason FROM telegram_cleanup_jobs ORDER BY message_id"),
                         [("prompt", "secret_cancelled"), ("secret", "secret_cancelled")])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM telegram_outbox"), [(0,)])

    def test_every_operation_that_can_be_approved_is_inside_or_outside(self):
        found = {item.name for item in self.runtime.registry.installed() if item.supports_signoff}
        self.assertEqual(found - set(safe_start.INSIDE) - KNOWN_OUTSIDE, set())
        self.assertEqual(set(safe_start.INSIDE) - found, set())
        self.assertEqual(set(safe_start.INSIDE) & KNOWN_OUTSIDE, set())

    def test_z_after_the_gate_opens_a_new_message_of_the_owner_turns_the_agent_on(self):
        agent, opener = self.seeded["coordinator_id"], self.runtime.native_chat.opener
        opener.wake = lambda *args, **kwargs: "waking"      # no session and no client is started
        with self.runtime.database.transaction() as uow:
            row = uow.repository("maintenance_state").get("service")
            uow.repository("maintenance_state").delete("service", expected_revision=row["revision"])
        with self.runtime.owned_preparation():
            self.runtime.native_chat.arbiter.submit(InputRequest(agent, "telegram", "telegram:new", "A new message"))
            self.assertEqual(opener.desired(agent), "running")
            # The inside change that was left alone is made, once.
            self.stand_in(self.runtime)
            self.runtime.application.signoffs.run_one(self.inside)
        self.assertEqual(one(self.runtime, "signoffs", self.inside)["state"], "applied")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM tags WHERE label='restored'"), [(1,)])


if __name__ == "__main__":
    unittest.main()
