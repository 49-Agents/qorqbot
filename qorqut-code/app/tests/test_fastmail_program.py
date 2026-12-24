"""The durable Fastmail mutation program: at most one post per request id, receipts only after that, a send is never retried, and a job
queued while Fastmail still named its account by the JMAP id completes once on the account that is connected now.

The engine is a fake that records the order of every call against the program's own checkpoints."""
import contextlib
from types import SimpleNamespace
import unittest

from qorqut_operations.background.programs import ProgramPending, ProgramRegistry, ProgramResult
from qorqut_operations.contracts import DomainError, new_id

from test_fastmail_support import ACCOUNT, ADDRESS, JMAP, FakeEngine, FakeHost, Provider, path

from qorqut_fastmail import operations as ops
from qorqut_fastmail import program as program_module
from qorqut_fastmail.client import action_digest
from qorqut_fastmail.program import MAX_ATTEMPTS, FastmailMutationProgram

COMPOSE = {"identity_id": "me", "from_address": ADDRESS, "to": ["friend@example.org"], "subject": "Hello", "body": "Hi there"}
JOB = "7d9a0a5e-4b61-4d7a-9c53-0d7f5e1b2a10"
# The definition every job queued before the conversion froze (taken from the program as it was); it must not change, or those
# jobs no longer match the program that runs them.
DEFINITION_DIGEST = "6360c1a48d894b990d5f3ea7ad8ddda7c1580b02a166c065b073e0bfac457e86"


class Events(list):
    pass


class RecordingEngine(FakeEngine):
    def __init__(self, events, routes=None):
        super().__init__(routes)
        self.events = events

    def request(self, method, path_, *, params=None, json=None, timeout=30, binary=False):
        self.events.append((method, path_.rsplit("/", 1)[-1]))
        return super().request(method, path_, params=params, json=json, timeout=timeout, binary=binary)


class Control:
    def __init__(self, events, operation="fastmail_send", arguments=None, attempts=0, saved=None, account=ACCOUNT):
        self.events, self.store, self.account = events, dict(saved or {}), account
        self.job = {"id": JOB, "attempts": attempts, "initiated_by_principal_id": new_id(),
                    "definition_ref_json": {"fastmail_operation": operation}}
        self.project_id = None
        self.args = {"scope": "global", "account_id": account, "operation": operation,
                     "arguments": arguments if arguments is not None else {**COMPOSE, "account_id": account}}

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
        """What the engine is posted: the typed fields with the engine's own id for the account."""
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
        self.program = FastmailMutationProgram(Provider(self.host))
        self.program._authorize = lambda control, args, uow: None        # authority is tested below on its own

    def control(self, **kwargs):
        return Control(self.events, **kwargs)

    def route(self, method, suffix, answer):
        self.engine.routes[(method, path(suffix))] = answer

    def run_program(self, control, recover=False):
        return (self.program.recover if recover else self.program.run)(control, control.args)

    def posts(self):
        return [event for event in self.events if event == ("POST", "actions")]


class DefinitionTests(unittest.TestCase):
    def test_the_frozen_definition_is_the_one_every_job_queued_before_the_conversion_holds(self):
        programs = ProgramRegistry()
        registered = program_module.register(programs, object())
        [definition] = list(programs)
        self.assertEqual(definition.id, "fastmail.account_mutation")
        self.assertEqual(definition.definition["digest"], DEFINITION_DIGEST)
        self.assertEqual((definition.external, definition.routine_allowed, definition.background_queue, definition.timeout_seconds),
                         (True, False, "email", 120))
        self.assertEqual((definition.global_capabilities, definition.scope_kinds), (("manage_fastmail",), ("global",)))
        self.assertIsInstance(registered, FastmailMutationProgram)


class DispatchTests(Base):
    def test_the_intent_is_recorded_before_the_one_post_and_the_receipt_is_saved(self):
        control = self.control()
        receipt = control.receipt()
        self.route("POST", "actions", receipt)

        result = self.run_program(control)

        self.assertEqual(list(self.events), [("checkpoint", "dispatch_intent"), ("POST", "actions"), ("checkpoint", "external_receipt")])
        self.assertIsInstance(result, ProgramResult)
        self.assertEqual(result.data["operation"], "fastmail_send")
        self.assertEqual(result.data["receipt"]["state"], "completed")
        intent = control.store["dispatch_intent"]
        self.assertEqual((intent["action"], intent["account_id"], intent["digest"]), ("send", ACCOUNT, receipt["digest"]))
        method, route, _, body = self.engine.calls[0]
        self.assertEqual((method, route), ("POST", path("actions")))
        self.assertEqual(body, {**control.request(), "request_id": JOB, "action": "send"})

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

    def test_an_engine_error_the_client_calls_retryable_keeps_the_job_waiting_instead_of_refusing_it(self):
        control = self.control()
        self.route("POST", "actions", DomainError("fastmail_request_failed", "x", retryable=True))
        self.assertIsInstance(self.run_program(control), ProgramPending)
        control = self.control(saved={"dispatch_intent": {"account_id": ACCOUNT}})
        self.route("GET", f"actions/{JOB}", DomainError("rate_limited", "x", retryable=True))
        self.assertIsInstance(self.run_program(control), ProgramPending)

    def test_a_refusal_of_the_post_ends_the_job_and_is_not_a_wait(self):
        control = self.control()
        self.route("POST", "actions", DomainError("account_sender_identity_denied", "x"))
        with self.assertRaises(DomainError) as caught:
            self.run_program(control)
        self.assertEqual(caught.exception.code, "fastmail_sender_identity_denied")
        self.assertEqual(len(self.posts()), 1)

    def test_a_prepared_or_uncertain_receipt_is_read_again_and_a_late_completion_is_seen(self):
        control = self.control()
        self.route("POST", "actions", control.receipt("prepared"))
        self.assertIsInstance(self.run_program(control), ProgramPending)
        self.route("GET", f"actions/{JOB}", control.receipt("uncertain"))
        self.assertIsInstance(self.run_program(control, recover=True), ProgramPending)
        self.route("GET", f"actions/{JOB}", control.receipt("completed"))
        self.assertEqual(self.run_program(control, recover=True).data["receipt"]["state"], "completed")
        self.assertEqual(len(self.posts()), 1)

    def test_after_eight_attempts_an_unconfirmed_job_ends_unconfirmed_and_never_as_a_guess(self):
        control = self.control(attempts=MAX_ATTEMPTS, saved={"dispatch_intent": {"account_id": ACCOUNT}})
        self.route("GET", f"actions/{JOB}", DomainError("operation_not_found", "x"))
        with self.assertRaises(DomainError) as caught:
            self.run_program(control)
        self.assertEqual((caught.exception.code, caught.exception.retryable), ("external_unconfirmed", False))

    def test_a_failed_receipt_is_a_refusal(self):
        control = self.control()
        self.route("POST", "actions", control.receipt("failed"))
        with self.assertRaises(DomainError) as caught:
            self.run_program(control)
        self.assertEqual(caught.exception.code, "external_failed")


class ReceiptTests(Base):
    def refused(self, **changes):
        control = self.control()
        self.route("POST", "actions", control.receipt(**changes))
        with self.assertRaises(DomainError) as caught:
            self.run_program(control)
        self.assertEqual(caught.exception.code, "external_result_invalid")

    def test_a_receipt_of_another_request_action_account_or_body_is_refused(self):
        self.refused(request_id="another")
        self.refused(action="create_draft")
        self.refused(account_id="fother")
        self.refused(digest="0" * 64)
        self.refused(digest="not-a-digest")
        self.refused(state="something")

    def test_a_receipt_that_still_names_the_account_by_its_jmap_id_is_not_this_accounts(self):
        self.refused(account_id=JMAP)


class LegacyJobTests(Base):
    """A send the owner approved while Fastmail was reached through an engine of its own froze the JMAP account id."""

    def test_a_job_queued_before_the_conversion_completes_once_on_the_account_connected_now(self):
        control = self.control(account=JMAP)
        self.assertEqual(control.args["account_id"], JMAP)
        self.assertEqual(control.args["arguments"]["account_id"], JMAP)
        self.route("POST", "actions", lambda params, body: control.receipt())

        first = self.run_program(control)
        restarted = self.run_program(control)               # the saved intent turns the next run into a read

        self.assertEqual(first.data["receipt"]["state"], "completed")
        self.assertEqual(restarted.data["receipt"]["state"], "completed")
        self.assertEqual(len(self.posts()), 1)
        [(_, route, _, body)] = [call for call in self.engine.calls if call[0] == "POST"]
        self.assertEqual((route, body["account_id"]), (path("actions"), ACCOUNT))
        self.assertEqual(control.store["dispatch_intent"]["account_id"], ACCOUNT)

    def test_the_approved_arguments_themselves_are_not_rewritten(self):
        control = self.control(account=JMAP)
        self.route("POST", "actions", control.receipt())
        self.run_program(control)
        self.assertEqual(control.args["arguments"]["account_id"], JMAP)

    def test_a_job_that_names_another_account_is_posted_as_named_and_the_engine_refuses_it(self):
        control = self.control(account="someone-else")
        self.route("POST", "actions", DomainError("account_identity_mismatch", "x"))
        with self.assertRaises(DomainError) as caught:
            self.run_program(control)
        self.assertEqual(caught.exception.code, "fastmail_account_mismatch")
        self.assertEqual(self.engine.calls[0][3]["account_id"], "someone-else")


class NotConnectedTests(Base):
    def test_before_anything_was_dispatched_a_missing_connection_waits_then_says_nothing_was_sent(self):
        self.host.connection_ = None
        waiting = self.run_program(self.control())
        self.assertIsInstance(waiting, ProgramPending)
        with self.assertRaises(DomainError) as caught:
            self.run_program(self.control(attempts=MAX_ATTEMPTS))
        self.assertEqual(caught.exception.code, "provider_unavailable")
        self.assertIn("nothing was sent", caught.exception.message)
        self.assertEqual(self.events, [])

    def test_after_the_intent_a_missing_connection_waits_then_ends_unconfirmed(self):
        self.host.connection_ = None
        control = self.control(saved={"dispatch_intent": {"account_id": ACCOUNT}})
        self.assertIsInstance(self.run_program(control), ProgramPending)
        control = self.control(attempts=MAX_ATTEMPTS, saved={"dispatch_intent": {"account_id": ACCOUNT}})
        with self.assertRaises(DomainError) as caught:
            self.run_program(control)
        self.assertEqual(caught.exception.code, "external_unconfirmed")
        self.assertEqual(self.events, [])


class ShapeTests(Base):
    def test_a_malformed_job_is_refused_before_the_engine_is_asked(self):
        for args in ({"scope": "project"}, {"scope": "global", "account_id": "", "operation": "fastmail_send", "arguments": {}},
                     {"scope": "global", "account_id": ACCOUNT, "operation": "nope", "arguments": {}},
                     {"scope": "global", "account_id": ACCOUNT, "operation": "fastmail_send", "arguments": []}):
            control = self.control()
            with self.assertRaises(DomainError) as caught:
                self.program.run(control, args)
            self.assertEqual(caught.exception.code, "invalid_plan")
        self.assertEqual(self.events, [])

    def test_pending_codes_no_longer_hold_a_code_the_client_never_raises(self):
        self.assertEqual(program_module.PENDING_CODES, frozenset({"operation_unavailable", "provider_unavailable"}))


if __name__ == "__main__":
    unittest.main()
