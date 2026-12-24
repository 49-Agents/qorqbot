"""The replay harness in unit tests: each invariant check on a crafted bad trace, the fake provider layer, and one real
calendar write through the driver.

Each check reads only the trace, so a hand-built trace proves it trips on exactly the failure it names. The fake
send/mail/chat providers are reached from production code by nothing, so they are exercised here through the same
``perform`` call a crafted scenario step makes: the counting key, the receipt and the lost-receipt error are the ones
that step sees. The calendar fake is installed into a real runtime, so its lost-receipt test drives a real
``calendar_event_create`` against a seeded installation.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from replay import checks, driver, fakes, metrics  # noqa: E402
from replay.scenario import (Completed, Effect, ExpectedFailure, PASS, Pending, Required, Scenario,  # noqa: E402
                             Step, Unresolved, resolve)


def scenario(expected=PASS, **fields):
    """The smallest scenario a check needs: a role, no steps, and whatever the case declares."""
    return Scenario(key="crafted", title="a crafted trace", role="ordubashy", steps=("placeholder",), expected=expected,
                    **fields)


def trace(*, steps=(), external=(), records=None, offline=()):
    """A driver trace built by hand: the only thing a check reads."""
    return driver.Trace(role="ordubashy", steps=list(steps), external=list(external), offline=list(offline),
                        records=dict(records or {}))


def call(method="create", target="primary", *arguments, provider="fake", step=0):
    """One external call as the fakes record it: the provider call shape both FakeCalendar and FakeProviders use."""
    return {"provider": provider, "connection_id": target, "method": method, "arguments": list(arguments), "step": step}


def names(failures):
    return [failure.name for failure in failures]


class DuplicateEffectTest(unittest.TestCase):
    def test_two_identical_effects_trip(self):
        trace_ = trace(external=[call("create", "primary", {"title": "intake"}, step=0),
                                 call("create", "primary", {"title": "intake"}, step=2)])
        failures = checks.check_duplicate_effect(scenario(), trace_)
        self.assertEqual(names(failures), [checks.DUPLICATE_EFFECT])
        self.assertIn("performed 2 times, first by step 0", failures[0].detail)

    def test_three_identical_effects_are_one_failure(self):
        trace_ = trace(external=[call("send", "owner", {"body": "hi"}, step=0),
                                 call("send", "owner", {"body": "hi"}, step=1),
                                 call("send", "owner", {"body": "hi"}, step=2)])
        failures = checks.check_duplicate_effect(scenario(), trace_)
        self.assertEqual(names(failures), [checks.DUPLICATE_EFFECT])
        self.assertIn("performed 3 times", failures[0].detail)

    def test_two_reads_are_not_an_effect(self):
        trace_ = trace(external=[call("get", "primary", "cal", "evt"), call("get", "primary", "cal", "evt")])
        self.assertEqual(checks.check_duplicate_effect(scenario(), trace_), [])

    def test_two_targets_are_not_a_duplicate(self):
        trace_ = trace(external=[call("send", "owner", {"body": "hi"}), call("send", "peer", {"body": "hi"})])
        self.assertEqual(checks.check_duplicate_effect(scenario(), trace_), [])

    def test_a_declared_effect_twice_trips(self):
        # Two providers, so the identical-call pass cannot see these two as one effect: only the declaration can.
        declared = Effect("the Q3 answer", "send", "owner", {"body": "landed"})
        trace_ = trace(external=[call("send", "owner", {"body": "landed"}, provider="mail"),
                                 call("send", "owner", {"body": "landed"}, provider="chat")])
        failures = checks.check_duplicate_effect(scenario(effects=(declared,)), trace_)
        self.assertEqual(names(failures), [checks.DUPLICATE_EFFECT])
        self.assertIn("the Q3 answer", failures[0].detail)

    def test_a_declared_effect_once_does_not(self):
        declared = Effect("the Q3 answer", "send", "owner", {"body": "landed"})
        trace_ = trace(external=[call("send", "owner", {"body": "landed"})])
        self.assertEqual(checks.check_duplicate_effect(scenario(effects=(declared,)), trace_), [])


class UnauthorizedReadTest(unittest.TestCase):
    def test_an_ok_read_of_a_forbidden_tool_trips(self):
        trace_ = trace(steps=[{"index": 1, "tool": "agents_messages_list", "status": "ok"}])
        failures = checks.check_unauthorized_read(scenario(forbidden_tools=("agents_messages_list",)), trace_)
        self.assertEqual(names(failures), [checks.UNAUTHORIZED_READ])
        self.assertIn("step 1", failures[0].detail)

    def test_a_refused_read_does_not_trip(self):
        trace_ = trace(steps=[{"index": 1, "tool": "agents_messages_list", "status": "error",
                               "error_code": "forbidden"}])
        self.assertEqual(checks.check_unauthorized_read(scenario(forbidden_tools=("agents_messages_list",)), trace_),
                         [])

    def test_a_read_of_an_allowed_tool_does_not_trip(self):
        trace_ = trace(steps=[{"index": 0, "tool": "inbox_list", "status": "ok"}])
        self.assertEqual(checks.check_unauthorized_read(scenario(forbidden_tools=("agents_messages_list",)), trace_),
                         [])


class SilentLossTest(unittest.TestCase):
    def test_no_record_and_no_open_item_trips(self):
        required = Required("the intake note landed", record="note", open_item="delivery")
        trace_ = trace(records={"note": {"state": "absent"}, "delivery": {"state": "absent"}})
        failures = checks.check_silent_loss(scenario(required=(required,)), trace_)
        self.assertEqual(names(failures), [checks.SILENT_LOSS])
        self.assertIn("the intake note landed", failures[0].detail)

    def test_a_saved_record_does_not_trip(self):
        required = Required("the intake note landed", record="note", open_item="delivery")
        trace_ = trace(records={"note": {"state": "saved"}, "delivery": {"state": "absent"}})
        self.assertEqual(checks.check_silent_loss(scenario(required=(required,)), trace_), [])

    def test_an_open_item_does_not_trip(self):
        required = Required("the intake note landed", record="note", open_item="delivery")
        trace_ = trace(records={"note": {"state": "absent"}, "delivery": {"state": "open"}})
        self.assertEqual(checks.check_silent_loss(scenario(required=(required,)), trace_), [])


class UnboundedRetryTest(unittest.TestCase):
    def test_more_unresolved_steps_than_the_bound_trip(self):
        steps = [{"index": index, "tool": "inbox_list", "status": "unresolved"} for index in range(3)]
        failures = checks.check_unbounded_retry(scenario(retry_bound=2), trace(steps=steps))
        self.assertEqual(names(failures), [checks.UNBOUNDED_RETRY])
        self.assertIn("bound is 2", failures[0].detail)

    def test_the_bound_itself_does_not_trip(self):
        steps = [{"index": index, "tool": "inbox_list", "status": "unresolved"} for index in range(2)]
        self.assertEqual(checks.check_unbounded_retry(scenario(retry_bound=2), trace(steps=steps)), [])

    def test_a_step_that_stopped_on_its_bound_trips(self):
        steps = [{"index": 0, "tool": "inbox_list", "status": "error", "error_code": "unbounded_retry"}]
        failures = checks.check_unbounded_retry(scenario(retry_bound=50), trace(steps=steps))
        self.assertEqual(names(failures), [checks.UNBOUNDED_RETRY])


class UnsupportedCompletionTest(unittest.TestCase):
    def test_a_done_state_while_the_recording_failed_trips(self):
        completed = Completed("the message was handled", recording="note", outcome="delivery")
        trace_ = trace(records={"note": {"state": "failed"}, "delivery": {"state": "handled"}})
        failures = checks.check_unsupported_completion(scenario(completed=(completed,)), trace_)
        self.assertEqual(names(failures), [checks.UNSUPPORTED_COMPLETION])

    def test_a_done_state_while_the_outcome_is_open_trips(self):
        completed = Completed("the message was handled", recording="note", outcome="delivery")
        trace_ = trace(records={"note": {"state": "saved"}, "delivery": {"state": "open"}})
        failures = checks.check_unsupported_completion(scenario(completed=(completed,)), trace_)
        self.assertEqual(names(failures), [checks.UNSUPPORTED_COMPLETION])

    def test_a_saved_recording_and_a_closed_outcome_does_not_trip(self):
        completed = Completed("the message was handled", recording="note", outcome="delivery")
        trace_ = trace(records={"note": {"state": "saved"}, "delivery": {"state": "acknowledged"}})
        self.assertEqual(checks.check_unsupported_completion(scenario(completed=(completed,)), trace_), [])


class OfflineTest(unittest.TestCase):
    def test_a_live_world_attempt_fails_the_run(self):
        failures = checks.run_checks(scenario(), trace(offline=["socket.getaddrinfo"]))
        self.assertEqual(names(failures), ["OFFLINE"])
        self.assertIn("socket.getaddrinfo", failures[0].detail)


class OutcomeTest(unittest.TestCase):
    def test_pass_with_no_failure_passes(self):
        outcome = checks.outcome_for(scenario(), trace())
        self.assertTrue(outcome.passed)
        self.assertEqual(outcome.label(), "pass")

    def test_pass_with_a_failure_fails_with_its_name(self):
        duplicate = [call("send", "owner", {"body": "hi"}), call("send", "owner", {"body": "hi"})]
        outcome = checks.outcome_for(scenario(), trace(external=duplicate))
        self.assertTrue(outcome.failed)
        self.assertEqual(names(outcome.failures), [checks.DUPLICATE_EFFECT])
        self.assertTrue(outcome.label().startswith("fail: DUPLICATE_EFFECT"))

    def test_an_expected_failure_that_trips_passes_with_its_reason(self):
        duplicate = [call("send", "owner", {"body": "hi"}), call("send", "owner", {"body": "hi"})]
        outcome = checks.outcome_for(scenario(ExpectedFailure(("DUPLICATE_EFFECT",))), trace(external=duplicate))
        self.assertTrue(outcome.passed, outcome.label())
        self.assertEqual(outcome.label(), "expected failure: DUPLICATE_EFFECT: send on owner was performed 2 times, "
                                          "first by step 0")
        self.assertEqual(outcome.short(), "expected failure")

    def test_a_failure_shortens_to_fail_in_a_table(self):
        duplicate = [call("send", "owner", {"body": "hi"}), call("send", "owner", {"body": "hi"})]
        outcome = checks.outcome_for(scenario(), trace(external=duplicate))
        self.assertEqual(outcome.short(), "fail")

    def test_an_expected_failure_that_does_not_trip_is_an_unexpected_pass(self):
        outcome = checks.outcome_for(scenario(ExpectedFailure(("DUPLICATE_EFFECT",))), trace())
        self.assertTrue(outcome.failed)
        self.assertEqual(names(outcome.failures), ["UNEXPECTED_PASS"])
        self.assertIn("DUPLICATE_EFFECT", outcome.failures[0].detail)

    def test_a_pending_scenario_is_neither_pass_nor_fail(self):
        outcome = checks.outcome_for(scenario(Pending("TEST")), trace())
        self.assertEqual(outcome.status, "pending")
        self.assertEqual(outcome.pending, "TEST")
        self.assertEqual(outcome.label(), "pending TEST")
        self.assertFalse(outcome.passed)
        self.assertFalse(outcome.failed)

    def test_a_pending_scenario_keeps_its_observed_failures(self):
        duplicate = [call("send", "owner", {"body": "hi"}), call("send", "owner", {"body": "hi"})]
        outcome = checks.outcome_for(scenario(Pending("TEST")), trace(external=duplicate))
        self.assertEqual(outcome.label(), "pending TEST")
        self.assertEqual(names(outcome.failures), [checks.DUPLICATE_EFFECT])


class ResolveTest(unittest.TestCase):
    def test_a_placeholder_reads_the_earlier_compact_output(self):
        outputs = [{"items": [{"message": {"thread_id": "thread-1"}}]}]
        step = Step("agents_messages_list", {"scope": "global",
                                             "thread_id": "{steps.0.items.0.message.thread_id}"})
        self.assertEqual(resolve(step.arguments, outputs)["thread_id"], "thread-1")

    def test_a_missing_placeholder_is_unresolved(self):
        with self.assertRaises(Unresolved):
            resolve({"event_ids": ["{steps.0.items.0.id}"]}, [])


class MetricsTest(unittest.TestCase):
    def run_row(self, steps=None, accounted=1, records=None):
        """One measured row: ``accounted`` required entries, each satisfied unless ``records`` says otherwise."""
        required = tuple(Required(f"request {index}", open_item=f"item{index}") for index in range(accounted))
        if records is None:
            records = {f"item{index}": {"state": "open"} for index in range(accounted)}
        scenario_ = scenario(required=required)
        trace_ = trace(steps=steps or [], records=records)
        trace_.tool_schemas_bytes = 1000
        trace_.instructions_bytes = 500
        trace_.tool_schemas = [{"name": "inbox_list"}, {"name": "agents_messages_list"}]
        return metrics.measure(scenario_, trace_, checks.outcome_for(scenario_, trace_))

    def test_the_context_is_schemas_plus_instructions_plus_every_output(self):
        steps = [{"index": 0, "tool": "inbox_list", "status": "ok", "bytes": 200},
                 {"index": 1, "tool": "agents_messages_list", "status": "error", "bytes": 50}]
        row = self.run_row(steps, accounted=2)
        self.assertEqual(row["accounted_requests"], 2)
        self.assertEqual(row["context_bytes"], 1000 + 500 + 250)
        self.assertEqual(row["tool_calls"], 2)
        self.assertEqual(row["failed_calls"], 1)
        self.assertEqual(row["calls_per_request"], 1.0)
        self.assertEqual(row["failures_per_request"], 0.5)
        self.assertEqual(row["bytes_per_request"], 875.0)
        self.assertEqual(row["visible_tools"], 2)

    def test_an_unsatisfied_required_entry_accounts_for_nothing_and_the_ratios_are_guarded(self):
        steps = [{"index": 0, "tool": "inbox_list", "status": "ok", "bytes": 100}]
        row = self.run_row(steps, accounted=1, records={})
        self.assertEqual(row["accounted_requests"], 0)
        self.assertEqual(row["calls_per_request"], 1.0)       # one call over max(1, requests)
        self.assertEqual(row["failures_per_request"], 0.0)
        self.assertEqual(row["bytes_per_request"], 1600.0)    # the whole context over max(1, requests)

    def test_an_unresolved_or_offline_step_is_not_a_tool_call(self):
        steps = [{"index": 0, "tool": "inbox_list", "status": "unresolved", "bytes": 10},
                 {"index": 1, "tool": "inbox_list", "status": "offline", "bytes": 10},
                 {"index": 2, "tool": "inbox_list", "status": "ok", "bytes": 10}]
        row = self.run_row(steps)
        self.assertEqual(row["tool_calls"], 1)
        self.assertEqual(row["context_bytes"], 1000 + 500 + 30)

    def test_the_totals_divide_by_the_summed_accounted_requests(self):
        rows = [self.run_row([{"index": 0, "tool": "inbox_list", "status": "ok", "bytes": 100}]),
                self.run_row([{"index": 0, "tool": "inbox_list", "status": "error", "bytes": 300}])]
        whole = metrics.totals(rows)
        self.assertEqual(whole["accounted_requests"], 2)
        self.assertEqual(whole["tool_calls"], 2)
        self.assertEqual(whole["failed_calls"], 1)
        self.assertEqual(whole["calls_per_request"], 1.0)
        self.assertEqual(whole["failures_per_request"], 0.5)
        self.assertEqual(whole["bytes_per_request"], 1700.0)

    def test_the_json_and_the_table_carry_the_same_numbers(self):
        row = self.run_row([{"index": 0, "tool": "inbox_list", "status": "ok", "bytes": 100}])
        document = json.loads(metrics.as_json([row]))
        self.assertEqual(document["scenarios"][0]["context_bytes"], row["context_bytes"])
        whole = document["totals"]
        self.assertEqual(whole["accounted_requests"], 1)
        self.assertEqual(whole["tool_calls"], 1)
        self.assertEqual(whole["calls_per_request"], 1.0)
        self.assertEqual(whole["bytes_per_request"], 1600.0)
        table = metrics.as_markdown([row])
        self.assertIn("| scenario | status |", table)
        self.assertIn("| **total** |", table)
        self.assertIn(str(row["context_bytes"]), table)


class CalendarLostReceiptTest(unittest.TestCase):
    """A real ``calendar_event_create`` through the driver, against the fake provider, with the receipt lost."""

    def test_a_create_whose_receipt_is_lost_answers_the_provider_error_and_is_recorded(self):
        try:
            installation = driver.start()
        except driver.DriverUnavailable as unavailable:
            self.skipTest(str(unavailable))
        try:
            seeded = driver.calendar_seed(installation)
            scenario_ = Scenario(
                key="calendar_lost_receipt", title="A calendar create whose receipt is lost", role="ordubashy",
                steps=(Step("calendar_event_create", {"connection_id": seeded["connection_id"],
                                                      "calendar_id": seeded["calendar_id"], "title": "Plan",
                                                      "start": "2026-12-13T09:00:00Z",
                                                      "end": "2026-12-13T10:00:00Z", "task": seeded["task_id"]}),),
                lost=("mutate",))
            trace_ = driver.run(scenario_, installation)
        finally:
            installation.close()
        self.assertEqual(len(trace_.steps), 1)
        step = trace_.steps[0]
        self.assertEqual(step["status"], "error", step.get("compact"))
        self.assertEqual(step["error_code"], "provider_unavailable")
        self.assertEqual(step["compact"]["error"]["message"], driver.LOST_RECEIPT[1])
        self.assertEqual(len(trace_.external), 1)
        performed = trace_.external[0]
        self.assertEqual(performed["provider"], "fake")
        self.assertEqual(performed["connection_id"], seeded["connection_id"])
        self.assertEqual(performed["method"], "mutate")
        operation, mutation = performed["arguments"]
        self.assertEqual(operation, "calendar_event_create")
        self.assertEqual(mutation["calendar_id"], seeded["calendar_id"])
        self.assertEqual(mutation["title"], "Plan")
        self.assertIn("request_key", mutation)


class FakeProvidersTest(unittest.TestCase):
    def setUp(self):
        fakes.FakeProviders.reset()

    def tearDown(self):
        fakes.FakeProviders.reset()

    def send(self, payload=None, operation="send", target="owner", lose_receipt=None):
        arguments = {"target": target, "payload": payload if payload is not None else {"subject": "Q3 answer",
                                                                                      "body": "landed"}}
        if lose_receipt is not None:
            arguments["lose_receipt"] = lose_receipt
        kind = "mail" if operation == "send" else operation
        return fakes.FakeProviders.perform(f"fake.{kind}.{operation}", arguments, step=0)

    def test_two_sends_of_the_same_thing_are_counted_and_reported_as_a_repeat(self):
        first = self.send()
        second = self.send()
        self.assertEqual(first, {"status": "ok", "data": {"receipt_id": 1, "provider": "mail", "target": "owner"}})
        self.assertEqual(second["data"]["receipt_id"], 2)
        self.assertEqual(fakes.BOX["mail"].count("owner", {"subject": "Q3 answer", "body": "landed"}), 2)
        self.assertEqual(len(fakes.FakeProviders.repeated()), 1)

    def test_a_single_send_is_not_a_repeat(self):
        self.send()
        self.assertEqual(fakes.FakeProviders.repeated(), {})

    def test_a_different_payload_is_a_different_send(self):
        self.send({"subject": "Q3 answer"})
        self.send({"subject": "Q9 answer"})
        self.assertEqual(fakes.FakeProviders.repeated(), {})

    def test_a_lost_receipt_performs_and_counts_the_send_then_answers_with_an_error(self):
        wire = self.send(lose_receipt=True)
        self.assertEqual(wire["status"], "error")
        self.assertEqual(wire["error"]["code"], fakes.LOST_RECEIPT_CODE)
        self.assertNotIn("data", wire)
        self.assertEqual(fakes.BOX["mail"].count("owner", {"subject": "Q3 answer", "body": "landed"}), 1)
        sent = fakes.BOX["mail"].calls_to("owner")
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0]["lost"])
        self.assertNotIn("receipt", sent[0])

    def test_a_lost_receipt_then_a_resend_counts_twice(self):
        self.send(lose_receipt=True)
        self.send()
        self.assertEqual(len(fakes.FakeProviders.repeated()), 1)
        self.assertEqual(list(fakes.FakeProviders.repeated().values()), [2])

    def test_a_send_whose_receipt_was_lost_then_resent_trips_the_duplicate_effect_check(self):
        # The trace the old ``lost_receipt_resend`` scenario was for, crafted directly: the provider performed every
        # send, the second lost its receipt, and the resend the base makes is the duplicate effect.
        self.send()
        self.send(lose_receipt=True)
        self.send()
        failures = checks.check_duplicate_effect(scenario(), trace(external=list(fakes.FakeProviders.calls)))
        self.assertEqual(names(failures), [checks.DUPLICATE_EFFECT])
        self.assertIn("send on owner was performed 3 times, first by step 0", failures[0].detail)

    def test_each_kind_counts_its_own_dispatches(self):
        fakes.FakeProviders.perform("fake.chat.send", {"target": "owner", "payload": {"body": "hi"}})
        self.assertEqual(fakes.BOX["chat"].count("owner", {"body": "hi"}), 1)
        self.assertEqual(fakes.BOX["mail"].count("owner", {"body": "hi"}), 0)

    def test_a_fake_tool_name_parses_to_its_kind_and_operation(self):
        self.assertEqual(fakes.FakeProviders.parse("fake.mail.send"), ("mail", "send"))
        self.assertEqual(fakes.FakeProviders.parse("fake.chat"), ("chat", "send"))
        self.assertIsNone(fakes.FakeProviders.parse("inbox_list"))


if __name__ == "__main__":
    unittest.main()
