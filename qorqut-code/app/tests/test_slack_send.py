"""Slack access and sending on a real store with the real Signoff path: who may use the tools, the proposal that sends
nothing, approval that queues one job, the program that posts once, and recovery that never posts again. Slack is a fake."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.background.programs import ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

sys.path.insert(0, str(Path(__file__).resolve().parent))
from slack_runtime import APP_TOKEN, TEXT, USER_TOKEN, Env  # noqa: E402

from qorqut_slack import access, store  # noqa: E402
from qorqut_slack.operations import OPERATION, PROGRAM, policy  # noqa: E402
from qorqut_slack.program import ATTEMPTS  # noqa: E402

THREAD = "1700000000.000200"


def posts(env):
    return [c for c in env.world["calls"] if c[0] == "post"]


class AccessTest(unittest.TestCase):
    def test_only_the_bound_global_ordubashy_passes(self):
        env = Env(self)
        self.assertEqual(env.require(env.coordinator)["team_id"], "T1")
        for who, ctx in (("owner", env.owner), ("worker", env.worker), ("other ordubashy", env.rt.other),
                         ("project scope", env.project_ctx()), ("delegated", env.delegated_ctx())):
            with self.subTest(who):
                with self.assertRaises(DomainError) as raised:
                    env.require(ctx)
                self.assertEqual(raised.exception.code, "forbidden")

    def test_not_set_up_is_one_fixed_refusal_without_caller_data(self):
        env = Env(self, connected=False)
        with self.assertRaises(DomainError) as raised:
            env.require(env.coordinator)
        self.assertEqual((raised.exception.code, str(raised.exception)), ("operation_unavailable", access.NOT_SET_UP))
        self.assertNotIn("slack_setup", access.NOT_SET_UP)
        self.assertIn("When the owner asks for it, set it up with extensions_setup.", access.NOT_SET_UP)
        self.assertNotIn(env.coordinator.principal_id, access.NOT_SET_UP)
        for name, args in (("slack_conversations", {}), ("slack_messages", {"conversation_id": "C100"}),
                           ("slack_search", {"query": "x"})):
            result = env.invoke(name, args)
            self.assertEqual(plain(result.error)["code"], "operation_unavailable")
            self.assertEqual(plain(result.error)["message"], access.NOT_SET_UP)
        self.assertEqual(env.world["calls"], [])

    def test_the_record_decides_who_is_bound(self):
        env = Env(self)
        with env.rt.database.read() as uow:
            self.assertEqual(access.bound_agent(env.rt.paths, uow), env.coordinator.principal_id)
            self.assertEqual(env.operations.bound_agent(uow), env.coordinator.principal_id)
        self.assertEqual(env.operations.settings()["user_id"], "U1")
        env.connect(agent_id=env.worker.principal_id)       # a general worker is not an Ordubashy: nobody is bound
        with env.rt.database.read() as uow:
            self.assertIsNone(access.bound_agent(env.rt.paths, uow))
        with self.assertRaises(DomainError) as raised:
            env.require(env.worker)
        self.assertEqual(raised.exception.code, "forbidden")
        env.connect()
        with env.rt.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET status='inactive' WHERE agent_id=?", (env.coordinator.principal_id,))
        with env.rt.database.read() as uow:
            self.assertIsNone(access.bound_agent(env.rt.paths, uow))
        store.delete(env.root)
        with env.rt.database.read() as uow:
            self.assertIsNone(access.bound_agent(env.rt.paths, uow))
            self.assertIsNone(env.operations.bound_agent(uow))
        self.assertIsNone(env.operations.settings())

    def test_a_record_that_cannot_be_read_hides_everything_and_leaks_nothing(self):
        env = Env(self)
        (env.root / "private" / "extensions" / "slack" / "connection.json").chmod(0o644)
        with env.rt.database.read() as uow:
            self.assertIsNone(access.bound_agent(env.rt.paths, uow))
        self.assertEqual(env.code(OPERATION, {"conversation_id": "C100", "text": TEXT}), "operation_unavailable")

    def test_through_the_engine_the_worker_and_the_owner_get_nothing(self):
        env = Env(self)
        self.assertEqual(env.code(OPERATION, {"conversation_id": "C100", "text": TEXT}, env.worker), "policy_denied")
        for ctx in (env.worker, env.owner):
            self.assertNotEqual(env.code("slack_conversations", {}, ctx), "ok")
        self.assertEqual(posts(env), [])

    def test_the_policy_needs_the_owners_grant_and_respects_a_deny(self):
        rules = None
        self.assertEqual(policy(OPERATION, {}, {}, rules, role_id="ordubashy", scope="global", resolve=None).mode, "deny")
        self.assertEqual(policy(OPERATION, {}, {OPERATION: "signoff"}, rules, role_id="ordubashy", scope="global", resolve=None).mode, "signoff")
        self.assertEqual(policy(OPERATION, {}, {OPERATION: "allow"}, rules, role_id="ordubashy", scope="global", resolve=None).mode, "signoff")
        self.assertEqual(policy(OPERATION, {}, {OPERATION: "deny"}, rules, role_id="ordubashy", scope="global", resolve=None).mode, "deny")
        for role in ("global-worker", "learning-applier", "project-worker"):
            self.assertEqual(policy(OPERATION, {OPERATION: "allow"}, {OPERATION: "signoff"}, rules, role_id=role, scope="global",
                                    resolve=None).mode, "deny", role)
        self.assertEqual(policy(OPERATION, {}, {OPERATION: "signoff"}, rules, role_id="ordubashy", scope="project", resolve=None).mode, "deny")


class ProposalTest(unittest.TestCase):
    def test_a_proposal_creates_a_signoff_and_sends_nothing(self):
        env = Env(self)
        row = env.propose()
        self.assertEqual((row["state"], row["category"], row["proposer_principal_id"]),
                         ("pending", "internal_change", env.coordinator.principal_id))
        self.assertEqual(posts(env), [])
        self.assertEqual(env.world["posted"], [])
        self.assertEqual(env.jobs(), [])
        self.assertEqual([c[0] for c in env.world["calls"]], ["auth_test", "info"])
        preview = row["preview_json"]
        shown = preview["changes"][0]
        self.assertEqual(shown["resource"]["resource_type"], "slack_account")
        self.assertEqual({f["path"]: f["after"] for f in shown["fields"]},
                         {"workspace": "Acme", "conversation_id": "C100", "conversation_name": "finance", "text": TEXT})
        self.assertEqual([c["resource"]["resource_type"] for c in preview["changes"]], ["slack_account"])
        self.assertEqual(env.signoff(row["id"])["state"], "pending")

    def test_a_thread_reply_shows_the_thread_and_a_direct_message_to_a_person_opens_the_conversation(self):
        env = Env(self)
        shown = env.propose(thread_ts=THREAD)["preview_json"]["changes"][0]["fields"]
        self.assertEqual({f["path"]: f["after"] for f in shown}, {"workspace": "Acme", "conversation_id": "C100",
                         "conversation_name": "finance", "thread_ts": THREAD, "text": TEXT})
        env = Env(self)
        args = {"user_id": "U0DANA", "text": TEXT}
        result = env.invoke(OPERATION, args)
        self.assertEqual(result.status, "signoff_required")
        fields = {f["path"]: f["after"] for f in env.signoff(result.signoff["id"])["preview_json"]["changes"][0]["fields"]}
        self.assertEqual((fields["conversation_id"], fields["conversation_name"]), ("D0DANA", "Dana"))
        self.assertIn(("open_dm", ("U0DANA",)), env.world["calls"])
        self.assertEqual(posts(env), [])

    def test_a_direct_dm_conversation_is_named_by_the_other_person(self):
        env = Env(self)
        fields = {f["path"]: f["after"] for f in env.propose(conversation_id="D200")["preview_json"]["changes"][0]["fields"]}
        self.assertEqual(fields["conversation_name"], "Dana")

    def test_bad_arguments_are_refused_with_fixed_text_and_no_slack_call(self):
        env = Env(self)
        bad = ({"text": TEXT}, {"conversation_id": "C100", "user_id": "U0DANA", "text": TEXT},
               {"conversation_id": "nope", "text": TEXT}, {"conversation_id": "C100", "text": ""},
               {"conversation_id": "C100", "text": "x" * 4001}, {"user_id": "bad", "text": TEXT},
               {"user_id": "U0DANA", "text": TEXT, "thread_ts": THREAD}, {"conversation_id": "C100", "text": TEXT, "thread_ts": "x"})
        for args in bad:
            with self.subTest(args=sorted(args)):
                result = env.invoke(OPERATION, args)
                self.assertEqual(plain(result.error)["code"], "validation_error")
                self.assertNotIn(TEXT, json.dumps(plain(result.error)))
        self.assertEqual(env.world["calls"], [])

    def test_an_unknown_conversation_says_only_that_conversation_is_unknown(self):
        env = Env(self)
        result = env.invoke(OPERATION, {"conversation_id": "C999", "text": TEXT})
        error = plain(result.error)
        self.assertEqual(error["code"], "not_found")
        self.assertIn("Slack sending itself is set up", error["message"])
        self.assertNotIn("C999", error["message"])

    def test_a_changed_workspace_or_user_identity_refuses_the_proposal(self):
        for change in ({"user_id": "U9"}, {"team_id": "T9"}):
            env = Env(self)
            env.world["identity"].update(change)
            self.assertEqual(env.code(OPERATION, {"conversation_id": "C100", "text": TEXT}), "forbidden")
            self.assertEqual(posts(env), [])

    def test_without_the_program_worker_nothing_can_be_proposed(self):
        env = Env(self, workers=False)
        result = env.invoke(OPERATION, {"conversation_id": "C100", "text": TEXT})
        self.assertEqual((plain(result.error)["code"], plain(result.error)["message"]), ("operation_unavailable", access.NOT_SET_UP))

    def test_without_the_owners_grant_the_tool_is_denied(self):
        env = Env(self)
        env.policy.granted = False
        self.assertEqual(env.code(OPERATION, {"conversation_id": "C100", "text": TEXT}), "policy_denied")

    def test_no_title_summary_or_effect_carries_the_recipient_or_the_text(self):
        env = Env(self)
        row = env.propose()
        preview = row["preview_json"]
        shown = json.dumps({"title": preview["title"], "effects": preview.get("effects"), "summary": preview.get("summary")})
        for value in (TEXT, "C100", "finance", "Acme", "U1"):
            self.assertNotIn(value, shown)
        self.assertEqual(preview["title"], "Send Slack message")


class ApprovalTest(unittest.TestCase):
    def test_a_rejected_proposal_queues_nothing_and_sends_nothing(self):
        env = Env(self)
        row = env.propose()
        result = env.rt.signoffs.review(env.owner, row["id"], decision="reject", feedback="No, not this one.", **env.binding(row))
        self.assertEqual(result.status, "ok", plain(result.error) if result.error else None)
        env.rt.signoffs.run_one(row["id"])
        self.assertEqual(env.signoff(row["id"])["decision_json"]["kind"], "reject")
        self.assertNotEqual(env.signoff(row["id"])["state"], "applied")
        self.assertEqual((env.jobs(), env.world["posted"], posts(env)), ([], [], []))

    def test_only_the_bound_ordubashy_and_the_owner_see_the_approval(self):
        """The extension's own privacy rule, through the host's narrowing of every Signoff reader."""
        from qorqut.signoffs.ports import PrivateSignoffVisibility
        from qorqut_slack.extension import Slack
        env = Env(self)
        slack = Slack()
        slack.operations = env.operations
        narrowing = PrivateSignoffVisibility(slack.private_signoffs())
        with env.rt.database.read() as uow:
            hidden = {who: OPERATION in narrowing.narrow(ctx, uow)[1] for who, ctx in (
                ("bound", env.coordinator), ("owner", env.owner), ("other ordubashy", env.rt.other), ("worker", env.worker),
                ("delegated", env.delegated_ctx()))}
        self.assertEqual(hidden, {"bound": False, "owner": False, "other ordubashy": True, "worker": True, "delegated": True})

    def test_approval_queues_exactly_one_job_and_posts_nothing(self):
        env = Env(self)
        job = env.approve(env.propose(thread_ts=THREAD))
        self.assertEqual(len(env.jobs()), 1)
        self.assertEqual(job["kind"], PROGRAM)
        self.assertEqual(job["arguments_json"], {"scope": "global", "team_id": "T1", "user_id": "U1", "conversation_id": "C100",
                                                 "text": TEXT, "thread_ts": THREAD})
        self.assertEqual(job["definition_ref_json"][OPERATION], {"operation": OPERATION, "agent_id": env.coordinator.principal_id})
        self.assertEqual(env.world["posted"], [])
        outside = json.dumps({k: v for k, v in job.items() if k != "arguments_json"}, default=str)
        self.assertNotIn(TEXT, outside)

    def test_a_job_without_a_thread_has_no_thread_field(self):
        env = Env(self)
        self.assertNotIn("thread_ts", env.approve(env.propose())["arguments_json"])

    def test_a_connection_changed_after_the_proposal_blocks_the_approval(self):
        env = Env(self)
        row = env.propose()
        env.connect(team_id="T2")
        result = env.rt.signoffs.review(env.owner, row["id"], decision="approve", **env.binding(row))
        env.rt.signoffs.run_one(row["id"])
        self.assertEqual(env.jobs(), [])
        self.assertNotEqual(env.signoff(row["id"])["state"], "applied")

    def test_revise_changes_only_the_text_and_needs_a_new_approval(self):
        env = Env(self)
        row = env.propose(thread_ts=THREAD)
        before = len(env.world["calls"])
        result = env.rt.signoffs.amend(env.owner, row["id"], changes={"text": "Edited text"}, proposal_revision=row["proposal_revision"],
                                       payload_hash=row["payload_hash"], expected_status_revision=row["status_revision"],
                                       idempotency_key=new_id())
        self.assertEqual(result.status, "ok", plain(result.error) if result.error else None)
        self.assertEqual(len(env.world["calls"]), before)       # editing performs no Slack I/O
        revised = env.signoff(plain(result.data)["signoff"]["id"])
        self.assertEqual(revised["state"], "pending")
        old = {f["path"]: f["after"] for f in row["preview_json"]["changes"][0]["fields"]}
        new = {f["path"]: f["after"] for f in revised["preview_json"]["changes"][0]["fields"]}
        self.assertEqual({k: v for k, v in new.items() if k != "text"}, {k: v for k, v in old.items() if k != "text"})
        self.assertEqual(new["text"], "Edited text")
        self.assertEqual(env.jobs(), [])
        job = env.approve(revised)
        self.assertEqual(job["arguments_json"], {"scope": "global", "team_id": "T1", "user_id": "U1", "conversation_id": "C100",
                                                 "text": "Edited text", "thread_ts": THREAD})
        # Only the text is editable.
        again = env.signoff(row["id"])
        refused = env.rt.signoffs.amend(env.owner, again["id"], changes={"conversation_id": "C200"}, proposal_revision=1,
                                        payload_hash="x", expected_status_revision=1, idempotency_key=new_id())
        self.assertNotEqual(refused.status, "accepted")


class ProgramTest(unittest.TestCase):
    def setUp(self):
        self.env = Env(self)

    def approved(self, **args):
        return self.env.approve(self.env.propose(**args))

    def test_an_approved_job_delivered_twice_sends_once(self):
        env = self.env
        job = env.approve(env.propose())
        self.assertIsInstance(env.run(job), ProgramResult)
        again = env.run(job)               # the queue delivers the same job again, as it does after a restart
        self.assertEqual(len(env.world["posted"]), 1)
        self.assertEqual(len(posts(env)), 1)
        self.assertIsInstance(again, ProgramResult)

    def test_the_program_posts_once_and_a_second_run_does_not(self):
        env, job = self.env, self.approved(thread_ts=THREAD)
        result = env.run(job)
        self.assertIsInstance(result, ProgramResult)
        self.assertEqual(env.world["posted"], [("C100", TEXT, THREAD)])
        receipt = result.data["receipt"]
        self.assertEqual((receipt["conversation_id"], receipt["state"], receipt["ts"]), ("C100", "accepted", "1800000000.000100"))
        control = env.control(job)
        intent = control.saved("dispatch_intent")
        self.assertEqual(set(intent), {"at", "oldest", "fingerprint"})
        from datetime import datetime
        from qorqut_slack.program import CLOCK_TOLERANCE
        # The search window opens a little before the intent, for a clock that runs ahead of Slack's.
        self.assertAlmostEqual(datetime.fromisoformat(intent["at"]).timestamp() - float(intent["oldest"]), CLOCK_TOLERANCE, delta=1.5)
        again = env.run(job, attempts=2)
        self.assertIsInstance(again, ProgramResult)
        self.assertEqual(len(env.world["posted"]), 1)
        self.assertEqual(len(posts(env)), 1)

    def test_the_intent_is_saved_before_the_post(self):
        env, job = self.env, self.approved()
        seen = []
        original = env.world["calls"].append
        control = env.control(job)

        class Watch(list):
            def append(self_, item):
                if item[0] == "post":
                    seen.append(control.saved("dispatch_intent"))
                original(item)
        env.world["calls"] = Watch()
        env.program.run(control, control.job["arguments_json"])
        self.assertEqual(len(seen), 1)
        self.assertIsNotNone(seen[0])

    def test_a_changed_identity_at_run_time_posts_nothing(self):
        env, job = self.env, self.approved()
        env.world["identity"]["user_id"] = "U9"
        with self.assertRaises(DomainError) as raised:
            env.run(job)
        self.assertEqual(raised.exception.code, "forbidden")
        self.assertEqual(posts(env), [])
        self.assertIsNone(env.control(job).saved("dispatch_intent"))

    def test_a_changed_saved_connection_at_run_time_posts_nothing(self):
        env, job = self.env, self.approved()
        env.connect(user_id="U9")
        env.world["calls"].clear()
        with self.assertRaises(DomainError) as raised:
            env.run(job)
        self.assertEqual(raised.exception.code, "forbidden")
        self.assertEqual(env.world["calls"], [])

    def test_a_rate_limit_before_the_intent_is_pending_and_leaves_no_intent(self):
        env, job = self.env, self.approved()
        env.world["failures"]["auth_test"] = [DomainError("slack_rate_limited", "x", retryable=True, details={"retry_after": 40})]
        result = env.run(job)
        self.assertEqual((type(result), result.retry_after), (ProgramPending, 40))
        self.assertIsNone(env.control(job).saved("dispatch_intent"))
        self.assertEqual(posts(env), [])
        self.assertIsInstance(env.run(job, attempts=2), ProgramResult)      # nothing was attempted, so it may still post
        self.assertEqual(len(env.world["posted"]), 1)

    def test_an_unreachable_slack_before_the_intent_is_pending_then_fails_without_claiming_it_may_have_sent(self):
        env, job = self.env, self.approved()
        env.world["failures"]["auth_test"] = DomainError("operation_unavailable", "down", retryable=True)
        self.assertIsInstance(env.run(job), ProgramPending)
        with self.assertRaises(DomainError) as raised:
            env.run(job, attempts=ATTEMPTS)
        self.assertEqual(raised.exception.code, "operation_unavailable")
        self.assertIn("nothing was sent", str(raised.exception))
        self.assertEqual(posts(env), [])

    def test_reconnect_required_fails_without_retry_before_and_at_the_post(self):
        env, job = self.env, self.approved()
        env.world["failures"]["auth_test"] = DomainError("slack_reconnect_required", "x")
        with self.assertRaises(DomainError) as raised:
            env.run(job)
        self.assertEqual(raised.exception.code, "slack_reconnect_required")
        self.assertEqual(posts(env), [])
        env.world["failures"].clear()
        env.world["failures"]["post"] = DomainError("slack_reconnect_required", "x")
        with self.assertRaises(DomainError) as raised:
            env.run(job)
        self.assertEqual(raised.exception.code, "slack_reconnect_required")
        self.assertEqual(env.world["posted"], [])

    def test_a_job_not_backed_by_an_approved_signoff_is_refused(self):
        env, job = self.env, self.approved()
        args = job["arguments_json"]

        def refused(control, arguments):
            with self.assertRaises(DomainError) as raised:
                env.program.run(control, arguments)
            self.assertEqual(raised.exception.code, "forbidden")
        control = env.control(job)
        control.job["definition_ref_json"] = {}
        refused(control, args)                                            # no marker
        real = env.control(job)
        control = NS(job={**real.job, "id": new_id()}, service=real.service, check=lambda **_: None,
                     saved=lambda name: None, checkpoint=lambda *a, **k: None)
        refused(control, args)                                            # no Signoff applied to this job
        refused(env.control(job), {**args, "text": "Something else entirely"})     # not what was approved
        refused(env.control(job), {**args, "conversation_id": "C999"})
        control = env.control(job)
        control.job["initiated_by_principal_id"] = env.worker.principal_id
        refused(control, args)                                            # a different proposer
        self.assertEqual(env.world["posted"], [])

    def test_a_malformed_job_is_refused(self):
        env, job = self.env, self.approved()
        for args in ({**job["arguments_json"], "extra": 1}, {k: v for k, v in job["arguments_json"].items() if k != "text"},
                     {**job["arguments_json"], "scope": "project"}):
            with self.assertRaises(DomainError) as raised:
                env.program.run(env.control(job), args)
            self.assertIn(raised.exception.code, ("invalid_plan", "validation_error"))
        self.assertEqual(env.world["posted"], [])

    def intent_without_receipt(self, **args):
        """The post went out (or not) and the process died: an intent is saved and no receipt."""
        env, job = self.env, self.approved(**args)
        env.world["failures"]["post"] = DomainError("operation_unavailable", "gone", retryable=True)
        self.assertIsInstance(env.run(job), ProgramPending)
        self.assertEqual(len(posts(env)), 1)
        self.assertIsNotNone(env.control(job).saved("dispatch_intent"))
        env.world["failures"].clear()
        return job

    def mine(self, **changes):
        return {"ts": "9999999999.000001", "user_id": "U1", "text": TEXT, "thread_ts": None, "reply_count": 0, "bot": False,
                "subtype": None, **changes}

    def test_after_an_intent_a_found_message_is_accepted_and_nothing_is_posted_again(self):
        env, job = self.env, self.intent_without_receipt()
        env.world["history"] = [self.mine(user_id="U0DANA", ts="9999999999.000000"), self.mine()]
        result = env.run(job, attempts=2)
        self.assertIsInstance(result, ProgramResult)
        self.assertEqual(result.data["receipt"]["ts"], "9999999999.000001")
        self.assertEqual(len(posts(env)), 1)
        history = [c for c in env.world["calls"] if c[0] == "history"][0]
        self.assertEqual(history[1][0], "C100")
        self.assertEqual(float(history[1][1]), float(env.control(job).saved("dispatch_intent")["oldest"]))
        self.assertIsInstance(env.run(job, attempts=3), ProgramResult)
        self.assertEqual(len(posts(env)), 1)

    def test_a_thread_is_recovered_from_its_replies(self):
        env, job = self.env, self.intent_without_receipt(thread_ts=THREAD)
        env.world["history"] = [self.mine(thread_ts=THREAD)]
        self.assertIsInstance(env.run(job, attempts=2), ProgramResult)
        self.assertEqual([c for c in env.world["calls"] if c[0] == "history"][0][1][2], THREAD)

    def test_after_an_intent_a_missing_message_stays_pending_and_ends_unconfirmed_never_reposting(self):
        env, job = self.env, self.intent_without_receipt()
        for other in ([], [self.mine(user_id="U0DANA")], [self.mine(text="different")], [self.mine(ts="1.000001")]):
            env.world["history"] = other
            self.assertIsInstance(env.run(job, attempts=2), ProgramPending)
        with self.assertRaises(DomainError) as raised:
            env.run(job, attempts=ATTEMPTS)
        self.assertEqual(raised.exception.code, "external_unconfirmed")
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(len(posts(env)), 1)

    def test_recovery_cannot_adopt_another_jobs_intent_and_survives_a_lookup_outage(self):
        env, job = self.env, self.intent_without_receipt()
        env.world["failures"]["history"] = DomainError("slack_rate_limited", "x", retryable=True, details={"retry_after": 99})
        result = env.run(job, attempts=2)
        self.assertEqual((type(result), result.retry_after), (ProgramPending, 99))
        env.world["failures"]["history"] = DomainError("slack_reconnect_required", "x")
        with self.assertRaises(DomainError) as raised:
            env.run(job, attempts=2)
        self.assertEqual(raised.exception.code, "slack_reconnect_required")
        with self.assertRaises(DomainError) as raised:
            env.program.recover(env.control(job, 2), {**job["arguments_json"], "text": "other text"})
        self.assertIn(raised.exception.code, ("forbidden", "external_result_invalid"))
        self.assertEqual(len(posts(env)), 1)

    def test_a_refusal_from_slack_at_the_post_fails_the_job_and_a_receipt_for_another_message_is_refused(self):
        env, job = self.env, self.approved()
        env.world["failures"]["post"] = DomainError("slack_error", "Slack refused the request (is_archived)")
        with self.assertRaises(DomainError) as raised:
            env.run(job)
        self.assertEqual(raised.exception.code, "slack_error")
        env2 = Env(self)
        job2 = env2.approve(env2.propose())
        env2.run(job2)
        control = env2.control(job2)
        with self.assertRaises(DomainError) as raised:
            env2.program.run(control, {**control.job["arguments_json"], "text": "other"})
        self.assertIn(raised.exception.code, ("forbidden", "external_result_invalid"))

    def test_no_error_or_result_carries_the_text_the_recipient_or_a_token(self):
        env, job = self.env, self.approved()
        env.world["failures"]["auth_test"] = DomainError("operation_unavailable", "down", retryable=True)
        with self.assertRaises(DomainError) as raised:
            env.run(job, attempts=ATTEMPTS)
        env.world["failures"].clear()
        env.world["failures"]["post"] = DomainError("operation_unavailable", "gone", retryable=True)
        env.run(job)
        env.world["failures"].clear()
        with self.assertRaises(DomainError) as unconfirmed:
            env.run(job, attempts=ATTEMPTS)
        for exc in (raised.exception, unconfirmed.exception):
            shown = json.dumps(plain(exc.to_dict()) if hasattr(exc, "to_dict") else str(exc))
            for value in (TEXT, "C100", "finance", USER_TOKEN, APP_TOKEN):
                self.assertNotIn(value, shown)

    def test_the_program_is_registered_for_the_slack_queue_and_cannot_be_a_routine(self):
        program = next(p for p in self.env.rt.programs if p.id == PROGRAM)
        self.assertEqual((program.background_queue, program.external, program.timeout_seconds, program.routine_allowed,
                          program.scope_kinds), ("slack", True, 120, False, ("global",)))
        self.assertTrue(callable(program.recover))


if __name__ == "__main__":
    unittest.main()
