"""The durable Gmail mutation program: at most one post per request id, receipts only after that, and a send is never retried.

The engine is a fake that records the order of every call against the program's own checkpoints."""
from types import SimpleNamespace
from unittest import mock
import contextlib
import unittest

import sys
from pathlib import Path as _Path

# The Google extension is a built-in folder beside the host (qorqut-code/extensions/google, its code under code/); it is not
# installed in the test environment.
sys.path.insert(0, str(_Path(__file__).resolve().parents[2] / "extensions" / "google" / "code"))

from qorqut_operations.background.programs import ProgramPending, ProgramRegistry, ProgramResult
from qorqut_operations.contracts import DomainError, canonical_hash, new_id

from qorqut_google.gmail import operations as ops
from qorqut_google.gmail import program as program_module
from qorqut_google.gmail.client import NOT_CONNECTED, GmailClient, action_digest
from qorqut_google.gmail.outcome import gmail_outcome
from qorqut_google.gmail.program import MAX_ATTEMPTS, GmailMutationProgram

from test_google_gmail_support import ACCOUNT, ADDRESS, FakeEngine, FakeHost, message, path

COMPOSE = {"identity_id": "me", "from_address": ADDRESS, "to": ["friend@example.org"], "subject": "Hello", "body": "Hi there"}
JOB = "7d9a0a5e-4b61-4d7a-9c53-0d7f5e1b2a10"


class Events(list):
    pass


class RecordingEngine(FakeEngine):
    def __init__(self, events, routes=None):
        super().__init__(routes)
        self.events = events

    def request(self, method, path_, *, params=None, json=None, timeout=30):
        self.events.append((method, path_.rsplit("/", 1)[-1]))
        return super().request(method, path_, params=params, json=json, timeout=timeout)


class Control:
    def __init__(self, events, operation="gmail_send", arguments=None, attempts=0, saved=None, source_digest=None):
        self.events, self.store = events, dict(saved or {})
        self.job = {"id": JOB, "attempts": attempts, "initiated_by_principal_id": new_id(),
                    "definition_ref_json": {"gmail_operation": operation}}
        self.project_id = None
        self.args = {"scope": "global", "account_id": ACCOUNT, "operation": operation,
                     "arguments": arguments if arguments is not None else {**COMPOSE, "account_id": ACCOUNT},
                     **({"source_digest": source_digest} if source_digest else {})}

        @contextlib.contextmanager
        def unit(*args, **kwargs):
            yield SimpleNamespace(connection=None)
        self.service = SimpleNamespace(database=SimpleNamespace(read=unit, transaction=unit), app=None)

    def saved(self, key):
        return self.store.get(key)

    def checkpoint(self, key, value, uow=None):
        self.events.append(("checkpoint", key))
        self.store[key] = value

    def check(self):
        pass

    def request(self):
        return {**ops.native_payload(self.args["operation"], self.args["arguments"]), "account_id": ACCOUNT}

    def receipt(self, state="completed", **fields):
        action = ops.ACTIONS[self.args["operation"]]
        return {"request_id": JOB, "account_id": ACCOUNT, "action": action, "state": state, "updated_at": "t",
                "digest": action_digest(JOB, action, self.request()), "result": {}, **fields}


class Base(unittest.TestCase):
    def setUp(self):
        self.events = Events()
        self.engine = RecordingEngine(self.events)
        self.host = FakeHost(self.engine)
        self.program = GmailMutationProgram(SimpleNamespace(gmail=GmailClient(self.host), access=lambda ctx, uow: None))
        self.program._authorize = lambda control, args, uow: None        # authority is tested below on its own

    def control(self, **kwargs):
        return Control(self.events, **kwargs)

    def route(self, method, suffix, answer):
        self.engine.routes[(method, path(suffix))] = answer

    def run_program(self, control, recover=False):
        return (self.program.recover if recover else self.program.run)(control, control.args)

    def posts(self):
        return [event for event in self.events if event == ("POST", "actions")]


class DispatchTests(Base):
    def test_the_intent_is_recorded_before_the_one_post_and_the_receipt_is_saved(self):
        control = self.control()
        receipt = control.receipt()
        self.route("POST", "actions", receipt)

        result = self.run_program(control)

        self.assertEqual(list(self.events), [("checkpoint", "dispatch_intent"), ("POST", "actions"), ("checkpoint", "external_receipt")])
        self.assertIsInstance(result, ProgramResult)
        self.assertEqual(result.data["operation"], "gmail_send")
        self.assertEqual(result.data["receipt"]["state"], "completed")
        intent = control.store["dispatch_intent"]
        self.assertEqual((intent["action"], intent["account_id"], intent["digest"]), ("send", ACCOUNT, receipt["digest"]))
        method, route, _, body = self.engine.calls[0]
        self.assertEqual((method, route), ("POST", path("actions")))
        self.assertEqual(body, {**control.request(), "request_id": JOB, "action": "send"})
        self.assertEqual(body["account_id"], ACCOUNT)

    def test_a_restart_after_the_intent_only_reads_the_receipt_and_never_posts_again(self):
        control = self.control(saved={"dispatch_intent": {"account_id": ACCOUNT}})
        self.route("GET", f"actions/{JOB}", control.receipt())

        result = self.run_program(control)         # ``run`` again, as after a restart: the saved intent turns it into a recovery

        self.assertEqual(list(self.events), [("GET", JOB)])
        self.assertEqual(result.data["receipt"]["state"], "completed")

    def test_a_lost_post_leaves_the_job_pending_and_every_later_run_reads_only(self):
        control = self.control()
        self.route("POST", "actions", DomainError("operation_unavailable", "down", retryable=True))

        first = self.run_program(control)
        self.engine.routes[("GET", path(f"actions/{JOB}"))] = DomainError("operation_not_found", "x")
        later = [self.run_program(control, recover=flag) for flag in (False, True)]

        self.assertIsInstance(first, ProgramPending)
        self.assertTrue(all(isinstance(item, ProgramPending) for item in later))
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.events.count(("GET", JOB)), 2)

    def test_after_the_bounded_attempts_a_pending_send_ends_unconfirmed_never_as_a_guess(self):
        control = self.control(attempts=MAX_ATTEMPTS, saved={"dispatch_intent": {"account_id": ACCOUNT}})
        self.engine.routes[("GET", path(f"actions/{JOB}"))] = DomainError("operation_not_found", "x")

        with self.assertRaises(DomainError) as raised:
            self.run_program(control)
        self.assertEqual((raised.exception.code, raised.exception.retryable), ("external_unconfirmed", False))
        self.assertEqual(self.posts(), [])

    def test_an_uncertain_receipt_keeps_the_job_pending_and_is_read_again_not_posted_again(self):
        control = self.control()
        self.route("POST", "actions", control.receipt("uncertain"))

        first = self.run_program(control)
        self.assertNotIn("external_receipt", control.store)
        self.route("GET", f"actions/{JOB}", control.receipt("completed"))
        second = self.run_program(control)

        self.assertIsInstance(first, ProgramPending)
        self.assertEqual(second.data["receipt"]["state"], "completed")
        self.assertEqual(len(self.posts()), 1)

    def test_a_failed_receipt_fails_the_job_and_names_only_a_fixed_code(self):
        control = self.control()
        self.route("POST", "actions", control.receipt("failed", result={"error": "reconnect_required", "provider_error": "secret@example.com"}))

        with self.assertRaises(DomainError) as raised:
            self.run_program(control)
        self.assertEqual((raised.exception.code, raised.exception.message), ("external_failed", "Gmail rejected the account action (reconnect_required)"))
        self.assertNotIn("secret", raised.exception.message)
        self.assertEqual(control.store["external_receipt"]["state"], "failed")

    def test_a_failure_detail_that_is_not_a_plain_code_is_left_out(self):
        control = self.control()
        self.route("POST", "actions", control.receipt("failed", result={"error": "Bad address: a@b.c"}))

        with self.assertRaises(DomainError) as raised:
            self.run_program(control)
        self.assertEqual(raised.exception.message, "Gmail rejected the account action")

    def test_a_saved_terminal_receipt_is_rebound_to_this_job_and_never_posts(self):
        control = self.control()
        control.store["external_receipt"] = control.receipt()

        self.assertEqual(self.run_program(control).data["receipt"]["state"], "completed")
        self.assertEqual(self.events, [])

    def test_the_engine_error_before_a_receipt_is_a_definite_failure_not_a_retry(self):
        control = self.control()
        self.route("POST", "actions", DomainError("google_sender_identity_denied", "no"))

        with self.assertRaises(DomainError) as raised:
            self.run_program(control)
        self.assertEqual(raised.exception.code, "google_sender_identity_denied")
        self.assertEqual(len(self.posts()), 1)


class ReceiptValidationTests(Base):
    def test_a_receipt_for_another_request_account_action_digest_or_state_is_refused(self):
        control = self.control()
        good = control.receipt()
        for changed in ({"request_id": "other"}, {"account_id": "gffffffffffffffff"}, {"action": "folder_create"}, {"digest": "0" * 64},
                        {"digest": "nothex"}, {"state": "queued"}):
            self.events.clear()
            self.engine.routes[("POST", path("actions"))] = {**good, **changed}
            with self.assertRaises(DomainError) as raised:
                self.run_program(self.control())
            self.assertEqual(raised.exception.code, "external_result_invalid", changed)
        with self.assertRaises(DomainError):
            self.program._validate_receipt("not a receipt", JOB, "send")


class ConnectionTests(Base):
    def test_not_connected_before_the_intent_ends_the_job_at_once_and_nothing_is_sent(self):
        self.host.connection_ = None
        control = self.control()

        with self.assertRaises(DomainError) as raised:
            self.run_program(control)
        self.assertEqual((raised.exception.code, raised.exception.retryable), ("operation_unavailable", False))
        self.assertEqual(raised.exception.message, NOT_CONNECTED + "; nothing was sent")
        self.assertEqual((self.events, control.store), ([], {}))

    def test_another_account_before_the_intent_ends_the_job_at_once_and_nothing_is_sent(self):
        self.host.connection_ = {**self.host.connection_, "account_id": "gffffffffffffffff"}

        with self.assertRaises(DomainError) as raised:
            self.run_program(self.control())
        self.assertIn("not the one this was approved for", raised.exception.message)
        self.assertEqual(self.events, [])

    def test_after_the_intent_a_missing_connection_stays_pending_then_unconfirmed(self):
        self.host.connection_ = None
        saved = {"dispatch_intent": {"account_id": ACCOUNT}}

        self.assertIsInstance(self.run_program(self.control(saved=saved)), ProgramPending)
        with self.assertRaises(DomainError) as raised:
            self.run_program(self.control(saved=saved, attempts=MAX_ATTEMPTS))
        self.assertEqual(raised.exception.code, "external_unconfirmed")
        self.assertEqual(self.events, [])


class ShapeTests(Base):
    def test_a_job_with_another_scope_account_or_operation_is_refused(self):
        for change in ({"scope": "project"}, {"account_id": ""}, {"operation": "gmail_message_delete"}, {"arguments": "x"}):
            control = self.control()
            control.args = {**control.args, **change}
            with self.assertRaises(DomainError) as raised:
                self.run_program(control)
            self.assertEqual(raised.exception.code, "invalid_plan", change)
        self.assertEqual(self.events, [])

    def test_a_tidy_change_posts_its_action_with_the_account_in_the_body(self):
        arguments = {"account_id": ACCOUNT, "message_id": "m1", "seen": True, "expected_state": "s1"}
        control = self.control(operation="gmail_message_update", arguments=arguments)
        self.route("POST", "actions", control.receipt())

        self.assertEqual(self.run_program(control).data["operation"], "gmail_message_update")
        body = self.engine.calls[0][3]
        self.assertEqual((body["action"], body["message_id"], body["account_id"], "expected_state" in body), ("message_update", "m1", ACCOUNT, True))

    def test_attachments_go_to_the_engine_as_data_base64(self):
        item = {"filename": "a.txt", "content_base64": "eA==", "content_type": "text/plain", "sha256": "0" * 64}
        control = self.control(arguments={**COMPOSE, "account_id": ACCOUNT, "attachments": [item]})
        self.route("POST", "actions", control.receipt())

        self.run_program(control)
        self.assertEqual(self.engine.calls[0][3]["attachments"], [{"filename": "a.txt", "data_base64": "eA==", "content_type": "text/plain",
                                                                   "sha256": "0" * 64}])

    def test_a_forward_is_checked_against_the_source_the_owner_approved_before_anything_is_recorded(self):
        source = {key: message("m1").get(key) for key in ("id", "from", "subject", "body", "attachments")}
        self.route("GET", "messages/m1", {"message": message("m1"), "expected_state": "s1"})
        arguments = {**COMPOSE, "account_id": ACCOUNT, "forward_message_id": "m1"}

        stale = self.control(operation="gmail_forward", arguments=arguments, source_digest="0" * 64)
        with self.assertRaises(DomainError) as raised:
            self.run_program(stale)
        self.assertEqual(raised.exception.code, "invalid_plan")
        self.assertEqual(stale.store, {})
        self.assertEqual(self.posts(), [])

        approved = self.control(operation="gmail_forward", arguments=arguments, source_digest=canonical_hash(source))
        self.route("POST", "actions", approved.receipt())
        self.assertEqual(self.run_program(approved).data["receipt"]["state"], "completed")
        self.assertEqual(len(self.posts()), 1)

    def test_the_program_is_registered_global_external_recoverable_and_never_a_routine(self):
        programs = ProgramRegistry()

        registered = program_module.register(programs, SimpleNamespace())

        (definition,) = list(programs)
        self.assertIsInstance(registered, GmailMutationProgram)
        self.assertEqual((definition.id, definition.scope_kinds, definition.external, definition.routine_allowed, definition.background_queue),
                         (ops.PROGRAM, ("global",), True, False, "google"))
        self.assertEqual(definition.global_capabilities, ("manage_gmail",))
        self.assertEqual(definition.recover, registered.recover)
        self.assertEqual(definition.timeout_seconds, 120)
        # The job names the program's own operation, as the program froze it before the tools were renamed: a job queued
        # before the rename is refused at dispatch if this definition changes.
        self.assertEqual(sorted(definition.input_schema["properties"]["operation"]["enum"]),
                         sorted(name.removeprefix("google_") for name in ops.MUTATIONS))


class AuthorityTests(unittest.TestCase):
    """The initiating principal's authority is rechecked at run, and a send must be backed by the owner's exact approval."""

    def setUp(self):
        self.calls = []
        app = SimpleNamespace(
            policy=SimpleNamespace(context_for=lambda principal, project_id, review_project_id, uow: SimpleNamespace(principal=principal)),
            authorize=lambda ctx, descriptor, targets, uow, namespace: self.calls.append(("authorize", descriptor, namespace)),
            registry=SimpleNamespace(get=lambda name: name, bind_arguments=lambda name, args: self.calls.append(("bind", name))))
        self.operations = SimpleNamespace(access=lambda ctx, uow: self.calls.append(("access",)))
        self.program = GmailMutationProgram(self.operations)
        self.control = Control(Events())
        self.control.service.app = app

    def authorize(self, control=None, plan_arguments=None):
        control = control or self.control
        plan = SimpleNamespace(arguments=plan_arguments if plan_arguments is not None else control.args["arguments"])
        with mock.patch("qorqut.background.approved_send.approved_send_plan", return_value=plan) as approved:
            self.program._authorize(control, control.args, None)
        return approved

    def test_a_send_job_is_authorized_and_backed_by_the_approved_plan(self):
        approved = self.authorize()

        self.assertEqual([call[0] for call in self.calls], ["authorize", "bind", "access"])
        approved.assert_called_once_with(self.control.job, self.control.args, "gmail_send", None)

    def test_a_send_whose_payload_differs_from_the_approved_plan_is_refused(self):
        with self.assertRaises(DomainError) as raised:
            self.authorize(plan_arguments={**COMPOSE, "account_id": ACCOUNT, "body": "Something else"})
        self.assertEqual(raised.exception.code, "forbidden")

    def test_a_job_without_its_bound_operation_is_refused(self):
        self.control.job["definition_ref_json"] = {}

        with self.assertRaises(DomainError) as raised:
            self.authorize()
        self.assertEqual(raised.exception.code, "forbidden")
        self.assertEqual(self.calls, [])

    def test_a_tidy_change_needs_authority_but_no_approved_send(self):
        control = Control(Events(), operation="gmail_message_update",
                          arguments={"account_id": ACCOUNT, "message_id": "m1", "seen": True, "expected_state": "s1"})
        control.service.app = self.control.service.app

        approved = self.authorize(control)

        approved.assert_not_called()
        self.assertEqual([call[0] for call in self.calls], ["authorize", "bind", "access"])


class FakeJobs:
    def __init__(self, job):
        self.job = job

    def repository(self, name, project_id=None):
        return SimpleNamespace(get=lambda identifier: self.job)


class OutcomeTests(unittest.TestCase):
    def outcome(self, state, job=None, operation="gmail_send"):
        row = {"operation_name": operation, "state": state, "apply_result_json": {"data": {"job_id": JOB}} if job is not None else {}}
        return gmail_outcome(row, FakeJobs(job))

    def job(self, state, result=None, error=None, kind=ops.PROGRAM):
        return {"kind": kind, "state": state, "result_json": result or {}, "error_json": error}

    def test_the_stage_follows_the_signoff_and_then_the_job(self):
        completed = {"data": {"receipt": {"state": "completed", "request_id": JOB}}}
        cases = [("pending", None, "awaiting_approval"), ("rejected", None, "cancelled"), ("conflicted", None, "failed"),
                 ("applied", None, "approved"), ("applied", self.job("queued"), "queued"), ("applied", self.job("running"), "running"),
                 ("applied", self.job("running", {"dispatch_intent": {"action": "send"}}), "reconciling"),
                 ("applied", self.job("succeeded", completed), "submitted"),
                 ("applied", self.job("failed", {"dispatch_intent": {"action": "send"}}, {"code": "external_unconfirmed"}), "unconfirmed"),
                 ("applied", self.job("failed", {"dispatch_intent": {"action": "send"}, "external_receipt": {"state": "failed"}}, {"code": "external_failed"}), "failed"),
                 ("applied", self.job("failed", {}, {"code": "operation_unavailable"}), "failed"),
                 ("applied", self.job("cancelled"), "cancelled"), ("applied", self.job("cancelled", {"dispatch_intent": {"action": "send"}}), "unconfirmed"),
                 ("applied", self.job("queued", kind="other.kind"), "approved")]
        for state, job, stage in cases:
            result = self.outcome(state, job)
            self.assertEqual((result["kind"], result["stage"]), ("account_email", stage), (state, job))
            self.assertEqual(result["provider_submission_accepted"], stage == "submitted")

    def test_an_error_is_reported_as_its_fixed_code_only(self):
        result = self.outcome("applied", self.job("failed", {}, {"code": "external_failed", "retryable": False, "message": "secret@example.com"}))

        self.assertEqual(result["error"], {"code": "external_failed", "retryable": False})

    def test_a_receipt_for_another_request_is_not_a_submission(self):
        result = self.outcome("applied", self.job("succeeded", {"data": {"receipt": {"state": "completed", "request_id": "other"}}}))

        self.assertNotEqual(result["stage"], "submitted")

    def test_only_the_three_sends_have_an_outcome(self):
        self.assertIsNone(self.outcome("applied", None, operation="gmail_message_update"))
        for name in ops.SENDING:
            self.assertEqual(self.outcome("pending", None, operation=name)["stage"], "awaiting_approval")


if __name__ == "__main__":
    unittest.main()
