"""MCP delivery of ordered receipts, including a command failure inside an ok result."""
import json
import unittest
from unittest.mock import AsyncMock, patch

from qorqut.transport import mcp, mcp_outcomes
from qorqut.transport.batches import NAME
from qorqut_operations.contracts import DomainError
from qorqut_operations.application.batches import descriptor as batch_descriptor
from qorqut_operations.application.registry import OperationRegistry

import test_mcp_gate_count as http


class BatchContractTest(unittest.TestCase):
    def test_receipt_selection_is_accepted_but_unrecognized_detail_is_rejected(self):
        registry = OperationRegistry()
        registry.register(batch_descriptor())
        args = {"operations": [{"id": "one", "operation": "sample_read", "arguments": {}}]}
        self.assertEqual(registry.bind_arguments(NAME, {**args, "result_detail": "receipts"})["result_detail"], "receipts")
        self.assertNotIn("result_detail", registry.bind_arguments(NAME, args))
        with self.assertRaises(DomainError):
            registry.bind_arguments(NAME, {**args, "result_detail": "other"})


class BatchResultsTest(unittest.IsolatedAsyncioTestCase):
    setUp = http.GateCountTests.setUp
    session = http.GateCountTests.session
    tool = staticmethod(http.GateCountTests.tool)

    async def call_batch(self, post, entries, **options):
        response = await post(self.tool(NAME, {"operations": entries, **options}))
        result = response.json()["result"]
        text = result["content"][0]["text"]
        return result, text, json.loads(text)

    async def batch(self, entries, **options):
        async with self.session() as post:
            return await self.call_batch(post, entries, **options)

    async def test_large_read_cannot_hide_a_later_write_or_the_reason_for_stopping(self):
        self.application.delays.update(read={"data": {"text": "Ī" * 4000}},
            write={"data": {"task": {"id": "TASK42", "revision": 2}}},
            refuse={"execute_error": DomainError("forbidden", "Denied")})
        entries = [{"id": str(i), "operation": name, "arguments": {}}
                   for i, name in enumerate(("read", "write", "refuse", "write"))]
        result, text, wire = await self.batch(entries)
        self.assertTrue(result["isError"])
        self.assertLessEqual(len(text), 9500)
        self.assertEqual(next(iter(wire)), "operation_statuses")
        self.assertEqual(wire["operation_statuses"], [
            {"id": "0", "status": "succeeded"}, {"id": "1", "status": "succeeded"},
            {"id": "2", "status": "failed", "error_code": "forbidden"},
            {"id": "3", "status": "not_run", "error_code": "operation_error"}])
        self.assertIn("result_cut", wire)
        self.assertEqual(wire["error"]["code"], "batch_incomplete")
        rows = wire["data"]["results"]
        self.assertTrue(rows[0]["detail_omitted"])
        self.assertEqual(rows[1]["result"]["data"]["task"]["id"], "TASK42")
        self.assertEqual(rows[2]["result"]["error"]["message"], "Denied")
        self.assertEqual(rows[3]["state"], "not_executed")
        self.assertEqual(result["structuredContent"]["data"]["results"][0]["result"]["data"]["text"], "Ī" * 4000)
        self.assertEqual(self.application.invoked, ["read", "write", "refuse"])

    async def test_twenty_long_labels_full_receipts_and_private_images(self):
        labels = [str(i).zfill(64) for i in range(20)]
        entries = [{"id": label, "operation": "a" * 100, "arguments": {}} for label in labels]
        replies = [{"status": "ok", "request_id": str(i).zfill(36), "data": {
            "task": {"id": "t" + str(i), "revision": 2, "notes": "x" * 4000},
            "attachment": {"content_base64": "AAAA" * 3000},
            "screenshot": {"_mcp_images": [{"data": "AQID", "mime_type": "image/png"}], "content_base64": "AQID"},
        }} for i in range(19)]
        replies.append({"status": "error", "request_id": "r", "error": {"code": "bad", "message": "b" * 11000}})
        with patch.object(self.transport, "_single_result", AsyncMock(side_effect=replies)) as invoke:
            result, text, wire = await self.batch(entries, on_non_ok="continue")
        self.assertEqual(invoke.await_count, 20)
        self.assertLessEqual(len(text), 9500)
        self.assertEqual([row["id"] for row in wire["operation_statuses"]], labels)
        self.assertEqual([row["id"] for row in wire["data"]["results"]], labels)
        self.assertEqual(wire["operation_statuses"][-1]["error_code"], "bad")
        for i, row in enumerate(wire["data"]["results"][:-1]):
            self.assertEqual(row["result"]["data"]["task"]["id"], "t" + str(i))
        self.assertEqual(len(result["content"]), 20)
        structured = result["structuredContent"]
        self.assertNotIn("_mcp_images", str(structured))
        self.assertNotIn("AQID", str(structured))
        for i, row in enumerate(structured["data"]["results"][:-1]):
            self.assertEqual(row["result"]["data"]["task"]["id"], "t" + str(i))
            self.assertEqual(row["result"]["data"]["attachment"]["content_base64"], "AAAA" * 3000)

    async def test_pending_approval_is_not_success_and_skipped_entries_are_indexed(self):
        entries = [{"id": str(i), "operation": "sample", "arguments": {}} for i in range(3)]
        pending = {"status": "signoff_required", "signoff": {"id": "s"}}
        with patch.object(self.transport, "_single_result", AsyncMock(return_value=pending)) as invoke:
            result, _, wire = await self.batch(entries)
        self.assertEqual(invoke.await_count, 1)
        self.assertTrue(result["isError"])
        self.assertEqual([row["status"] for row in wire["operation_statuses"]], ["signoff_required", "not_run", "not_run"])
        self.assertEqual(wire["data"]["results"][0]["result"], pending)

    async def test_continue_preserves_approvals_async_jobs_and_later_writes(self):
        replies = [{"status": "error", "error": {"code": "needs_fix"}},
                   {"status": "signoff_required", "signoff": {"id": "s"}},
                   {"status": "accepted", "job": {"id": "j"}},
                   {"status": "ok", "data": {"receipt": "committed"}}]
        entries = [{"id": str(i), "operation": "sample", "arguments": {}} for i in range(4)]
        with patch.object(self.transport, "_single_result", AsyncMock(side_effect=replies)):
            result, text, wire = await self.batch(entries, on_non_ok="continue")
        self.assertTrue(result["isError"])
        self.assertNotIn("structuredContent", result)
        self.assertEqual([row["status"] for row in wire["operation_statuses"]],
                         ["failed", "signoff_required", "accepted", "succeeded"])
        self.assertEqual([row["result"] for row in wire["data"]["results"]], replies)
        self.assertLess(text.index("succeeded"), text.index("committed"))

    async def test_ordinary_success_stays_success(self):
        entries = [{"id": "a", "operation": "sample_read", "arguments": {}}]
        result, _, wire = await self.batch(entries)
        self.assertFalse(result["isError"])
        self.assertEqual(wire["operation_statuses"], [{"id": "a", "status": "succeeded"}])
        self.assertNotIn("structuredContent", result)
        self.assertNotIn("request_id", wire["data"]["results"][0]["result"])

    async def test_default_large_success_still_returns_full_output(self):
        entry = [{"id": "read", "operation": "sample_read", "arguments": {}}]
        reply = {"status": "ok", "data": {"text": "z" * 20_000}}
        with patch.object(self.transport, "_single_result", AsyncMock(return_value=reply)):
            result, _, wire = await self.batch(entry)
        self.assertFalse(result["isError"])
        self.assertNotIn("structuredContent", result)
        self.assertEqual(wire["data"]["results"][0]["result"], reply)
        self.assertNotIn("result_cut", wire)

    async def test_receipts_are_opt_in_and_do_not_return_large_read_outputs(self):
        entries = [{"id": f"read{i}", "operation": "sample_read", "arguments": {}} for i in range(20)]
        replies = [{"status": "ok", "request_id": f"r{i}", "data": {
            "message": {"id": f"message{i}"}, "body": "PRIVATE-BODY-" + "x" * 10_000,
            "image": {"_mcp_images": [{"data": "AQID", "mime_type": "image/png"}]},
        }} for i in range(20)]
        with patch.object(self.transport, "_single_result", AsyncMock(side_effect=replies)) as invoke:
            result, text, wire = await self.batch(entries, result_detail="receipts")
        self.assertEqual(invoke.await_count, 20)
        self.assertFalse(result["isError"])
        self.assertLessEqual(len(text), mcp_outcomes.BATCH_ERROR_BUDGET)
        self.assertNotIn("structuredContent", result)
        self.assertEqual(len(result["content"]), 1)
        self.assertNotIn("PRIVATE-BODY", json.dumps(result))
        self.assertNotIn("AQID", json.dumps(result))
        self.assertEqual([x["id"] for x in wire["operation_statuses"]], [x["id"] for x in entries])
        self.assertEqual([x["status"] for x in wire["operation_statuses"]], ["succeeded"] * 20)
        self.assertEqual(wire["data"]["results"][0]["result"]["data"]["message"]["id"], "message0")
        self.assertEqual(wire["result_cut"]["reason"], "receipt_only")
        self.assertIn("not returned or saved", wire["result_cut"]["note"])

    async def test_receipts_keep_uncertain_approval_job_and_skipped_states(self):
        entries = [{"id": str(i), "operation": "sample", "arguments": {}} for i in range(5)]
        replies = [{"status": "signoff_required", "signoff": {"id": "S1", "state": "pending"}},
                   {"status": "accepted", "job": {"id": "J1", "state": "queued"}},
                   {"status": "error", "error": {"code": "internal_error", "details": {"effect_uncertain": True}}},
                   {"status": "ok", "data": {"task": {"id": "T1", "revision": 4}}}]
        with patch.object(self.transport, "_single_result", AsyncMock(side_effect=replies)):
            result, _, wire = await self.batch(entries[:4], on_non_ok="continue", result_detail="receipts")
        self.assertTrue(result["isError"])
        self.assertNotIn("structuredContent", result)
        self.assertEqual([x["status"] for x in wire["operation_statuses"]],
                         ["signoff_required", "accepted", "uncertain", "succeeded"])
        rows = wire["data"]["results"]
        self.assertEqual(rows[0]["result"]["signoff"]["id"], "S1")
        self.assertEqual(rows[1]["result"]["job"]["id"], "J1")
        self.assertTrue(rows[2]["result"]["error"]["details"]["effect_uncertain"])
        self.assertEqual(rows[3]["result"]["data"]["task"]["revision"], 4)

    async def test_receipts_keep_skipped_states_without_running_them(self):
        entries = [{"id": str(i), "operation": "sample", "arguments": {}} for i in range(5)]
        pending = {"status": "signoff_required", "signoff": {"id": "S1", "state": "pending"}}
        with patch.object(self.transport, "_single_result", AsyncMock(return_value=pending)) as invoke:
            result, _, wire = await self.batch(entries, result_detail="receipts")
        self.assertEqual(invoke.await_count, 1)
        self.assertEqual([x["status"] for x in wire["operation_statuses"]],
                         ["signoff_required"] + ["not_run"] * 4)
        self.assertEqual([r["reason"] for r in wire["data"]["results"][1:]], ["operation_signoff_required"] * 4)

    async def test_receipts_remain_bounded_with_long_extension_identifiers(self):
        entries = [{"id": str(i).zfill(64), "operation": "sample", "arguments": {}} for i in range(20)]
        reply = {"status": "ok", "request_id": "z" * 20_000, "data": {"task": {"id": "z" * 20_000}}}
        with patch.object(self.transport, "_single_result", AsyncMock(return_value=reply)):
            result, text, wire = await self.batch(entries, result_detail="receipts")
        self.assertLessEqual(len(text), mcp_outcomes.BATCH_ERROR_BUDGET)
        self.assertNotIn("structuredContent", result)
        self.assertEqual([r["id"] for r in wire["data"]["results"]], [e["id"] for e in entries])
        self.assertTrue(all(r["detail_omitted"] for r in wire["data"]["results"]))

    async def test_oversize_fallback_preserves_each_uncertain_and_approval_status(self):
        # Even when per-row detail must be discarded, the bounded index must
        # correlate each client label to uncertainty, approval or accepted state.
        entries = [{"id": str(i).zfill(64), "operation": "s" * 100, "arguments": {}}
                   for i in range(20)]
        huge = "z" * 20_000
        replies, expected = [], []
        for i in range(20):
            if i % 6 == 0:
                replies.append({"status": "error", "request_id": huge,
                                "error": {"code": "internal_error", "details": {"effect_uncertain": True}}})
                expected.append("uncertain")
            elif i % 6 == 1:
                replies.append({"status": "signoff_required", "request_id": huge,
                                "signoff": {"id": huge, "state": "pending"}})
                expected.append("signoff_required")
            elif i % 6 == 2:
                replies.append({"status": "accepted", "request_id": huge,
                                "job": {"id": huge, "state": "queued"}})
                expected.append("accepted")
            elif i % 6 == 3:
                replies.append({"status": "ok", "request_id": huge, "receipt_id": "invalid-id",
                                "data": {"message_id": huge, "state": "queued", "body": "SECRET-BODY-" + huge}})
                expected.append("queued")
            elif i % 6 == 4:
                replies.append({"status": "ok", "request_id": huge, "receipt_id": "ab23cd",
                                "data": {"event_state": "partial", "partial": True,
                                         "saved": [{"clause": f"c{n}", "kind": "result", "id": huge} for n in range(1, 6)],
                                         "remaining": [f"c{n}" for n in range(6, 26)],
                                         "missing": [{"clause": f"c{n}", "kind": "track",
                                                      "fields": ["task_id", "description", "next_actor_id"]}
                                                     for n in range(26, 46)],
                                         "conflicts": [{"clause": "c46", "kind": "answer", "reason": "PRIVATE-DIAGNOSTIC-" + huge}]}})
                expected.append("incomplete")
            else:
                replies.append({"status": "ok", "request_id": huge,
                                "data": {"signoff": {"id": huge, "state": "approved", "receipt_id": "ef45gh"},
                                         "body": "SECRET-BODY-" + huge}})
                expected.append("succeeded")
        async with self.session() as post:
            # Normal projection when it fits preserves lists and proof IDs without dropping breakdowns.
            small_entries = entries[3:6]
            with patch.object(self.transport, "_single_result", AsyncMock(side_effect=replies[3:6])):
                small_result, small_text, small_wire = await self.call_batch(
                    post, small_entries, on_non_ok="continue", result_detail="receipts")
            self.assertFalse(small_result["isError"])
            self.assertLessEqual(len(small_text), mcp_outcomes.BATCH_ERROR_BUDGET)
            self.assertEqual([r["status"] for r in small_wire["operation_statuses"]], expected[3:6])
            self.assertNotIn("receipt_id", small_wire)
            self.assertNotIn("receipt_id", small_wire["data"]["results"][0]["result"])
            self.assertEqual(small_wire["data"]["results"][1]["result"]["receipt_id"], "ab23cd")
            self.assertEqual(small_wire["data"]["results"][1]["result"]["data"]["missing"][0],
                             {"clause": "c26", "kind": "track", "fields": ["task_id", "description", "next_actor_id"]})
            self.assertEqual(small_wire["data"]["results"][2]["result"]["data"]["signoff"]["receipt_id"], "ef45gh")
            self.assertNotIn("SECRET-BODY", small_text)
            self.assertNotIn("PRIVATE-DIAGNOSTIC", small_text)

            # Final oversize projection across 20 maximum-length labels stays under budget and preserves facts.
            with patch.object(self.transport, "_single_result", AsyncMock(side_effect=replies)) as invoke:
                result, text, wire = await self.call_batch(
                    post, entries, on_non_ok="continue", result_detail="receipts")
            self.assertEqual(invoke.await_count, 20)
            self.assertLessEqual(len(text), mcp_outcomes.BATCH_ERROR_BUDGET)
            self.assertNotIn("structuredContent", result)
            self.assertEqual(len(result["content"]), 1)
            self.assertEqual([row["id"] for row in wire["operation_statuses"]], [e["id"] for e in entries])
            self.assertEqual([row["status"] for row in wire["operation_statuses"]], expected)
            self.assertEqual([row["id"] for row in wire["data"]["results"]], [e["id"] for e in entries])
            self.assertFalse(wire["data"]["all_ok"])
            self.assertNotIn("receipt_id", wire)
            self.assertNotIn("SECRET-BODY", text)
            self.assertNotIn("PRIVATE-DIAGNOSTIC", text)
            self.assertIn("do not repeat writes", wire["result_cut"]["note"])
            self.assertIn("inbox_list(event_id)", wire["result_cut"]["note"])
            rows = wire["data"]["results"]
            self.assertNotIn("receipt_id", rows[3]["result"])
            self.assertEqual(rows[3]["result"]["data"]["state"], "queued")
            self.assertEqual(rows[4]["result"]["receipt_id"], "ab23cd")
            self.assertEqual(rows[4]["result"]["data"]["event_state"], "partial")
            self.assertTrue(rows[4]["result"]["data"]["partial"])
            self.assertTrue(rows[4]["result"]["data"]["breakdown_omitted"])
            self.assertEqual(rows[4]["result"]["data"]["counts"],
                             {"saved": 5, "remaining": 20, "missing": 20, "conflicts": 1, "pending": 0})
            self.assertNotIn("missing", rows[4]["result"]["data"])
            self.assertEqual(rows[5]["result"]["data"]["signoff"]["receipt_id"], "ef45gh")

            # Worst-case 20 maximum-length labels all hitting minimal fallback still fit within budget.
            worst = [{"status": "ok", "request_id": huge, "receipt_id": "ab23cd",
                      "data": {"event_state": "partial", "partial": True,
                               "remaining": [f"c{n}" for n in range(1, 21)],
                               "missing": [{"clause": f"c{n}", "kind": "track", "fields": ["task_id"]} for n in range(21, 41)],
                               "signoff": {"id": huge, "state": "approved", "receipt_id": "ef45gh"},
                               "timeline_omitted": True}}
                     for _ in range(20)]
            with patch.object(self.transport, "_single_result", AsyncMock(side_effect=worst)):
                w_result, w_text, w_wire = await self.call_batch(post, entries, result_detail="receipts")
            self.assertFalse(w_result["isError"])
            self.assertLessEqual(len(w_text), mcp_outcomes.BATCH_ERROR_BUDGET)
            self.assertEqual([r["id"] for r in w_wire["operation_statuses"]], [e["id"] for e in entries])
            self.assertEqual([r["status"] for r in w_wire["operation_statuses"]], ["incomplete"] * 20)
            self.assertEqual([r["id"] for r in w_wire["data"]["results"]], [e["id"] for e in entries])
            self.assertTrue(all(r["timeline_omitted"] for r in w_wire["data"]["results"]))
            self.assertTrue(all(r["result"]["receipt_id"] == "ab23cd" for r in w_wire["data"]["results"]))
            self.assertTrue(all(r["result"]["data"]["signoff"]["receipt_id"] == "ef45gh" for r in w_wire["data"]["results"]))
            self.assertTrue(all(r["result"]["data"]["breakdown_omitted"] for r in w_wire["data"]["results"]))
            self.assertTrue(all(r["result"]["data"]["counts"]["remaining"] == 20
                                and r["result"]["data"]["counts"]["missing"] == 20
                                for r in w_wire["data"]["results"]))

    async def test_receipts_delivery_switch_skips_extension_notes_on_registered_agent_caller(self):
        base_caller = self.caller

        class AgentCaller(mcp.RegisteredAgentCaller):
            def __init__(self):
                pass

            exposes = base_caller.exposes
            check_operation = base_caller.check_operation
            validate_options = base_caller.validate_options
            validate_arguments = base_caller.validate_arguments
            identity = base_caller.identity
            invocation_context = base_caller.invocation_context
            authenticate = base_caller.authenticate
            check_batch = base_caller.check_batch

        self.transport.caller = AgentCaller()
        try:
            spy = AsyncMock(side_effect=lambda name, op, value, actor, req_id: value)
            with patch.object(self.transport, "_extension_notes", spy):
                async with self.session() as post:
                    await self.call_batch(post, [{"id": "one", "operation": "sample_read", "arguments": {}}],
                                          result_detail="receipts")
                    self.assertEqual(spy.await_count, 0)
                    await self.call_batch(post, [{"id": "one", "operation": "sample_read", "arguments": {}}])
                    self.assertEqual(spy.await_count, 1)
        finally:
            self.transport.caller = base_caller

    async def test_receipts_mixed_send_batch_preserves_actual_statuses_and_summary(self):
        entries = [{"id": "q", "operation": "tg_send", "arguments": {}},
                   {"id": "u", "operation": "tg_send_alias", "arguments": {}},
                   {"id": "s", "operation": "tg_file_send", "arguments": {}}]
        replies = [{"status": "ok", "data": {"message_id": "m1", "state": "queued"}},
                   {"status": "ok", "data": {"message_id": "m2", "state": "uncertain", "error_code": "provider_timeout"}},
                   {"status": "ok", "data": {"message_id": "m3", "state": "sent"}}]
        with patch.object(self.transport, "_single_result", AsyncMock(side_effect=replies)):
            result, _, wire = await self.batch(entries, result_detail="receipts")
        self.assertFalse(result["isError"])
        self.assertEqual(wire["status"], "ok")
        self.assertFalse(wire["data"]["all_ok"])
        self.assertEqual(wire["operation_statuses"], [
            {"id": "q", "status": "queued"},
            {"id": "u", "status": "uncertain", "error_code": "provider_timeout"},
            {"id": "s", "status": "succeeded"}])
        rows = wire["data"]["results"]
        self.assertEqual([r["result"]["status"] for r in rows], ["ok", "ok", "ok"])
        self.assertEqual([r["result"]["data"]["state"] for r in rows], ["queued", "uncertain", "sent"])
        self.assertEqual([r["result"]["data"]["message_id"] for r in rows], ["m1", "m2", "m3"])

    async def test_receipts_job_only_nested_task_and_pre_bounded_capture(self):
        self.application.delays.update(
            job_write={"data": {"job_id": "J9"}},
            task_write={"data": {"task": {"id": "T1", "status": "open", "work_status": "working"}}},
            timeline_obj={"data": {"state": {"goal": "keep"}, "text": "x" * 50_000}},
            huge_resolve={"data": {"event_state": "partial",
                                   "remaining": [f"c{i}" for i in range(1, 10)],
                                   "missing": [{"clause": f"c{i}", "kind": "track", "fields": ["task_id"]}
                                               for i in range(10, 20)],
                                   "extra_blob": "B" * 50_000}},
        )
        entries = [
            {"id": "job", "operation": "job_write", "arguments": {}},
            {"id": "task", "operation": "task_write", "arguments": {}},
            {"id": "obj", "operation": "timeline_obj", "arguments": {}},
            {"id": "res", "operation": "huge_resolve", "arguments": {}},
        ]
        result, text, wire = await self.batch(entries, result_detail="receipts")
        self.assertFalse(result["isError"])
        self.assertLessEqual(len(text), mcp_outcomes.BATCH_ERROR_BUDGET)
        self.assertEqual(wire["operation_statuses"], [
            {"id": "job", "status": "accepted"},
            {"id": "task", "status": "succeeded"},
            {"id": "obj", "status": "succeeded"},
            {"id": "res", "status": "incomplete"},
        ])
        self.assertFalse(wire["data"]["all_ok"])
        rows = wire["data"]["results"]
        self.assertNotIn("state", rows[2]["result"].get("data", {}))
        self.assertEqual(rows[3]["result"]["data"]["counts"],
                         {"saved": 0, "remaining": 9, "missing": 10, "conflicts": 0, "pending": 0})
        self.assertEqual(len(rows[3]["result"]["data"]["missing"]), 10)
        self.assertNotIn("BBBB", text)

    async def test_receipts_inbox_resolution_outcomes_and_stop_behavior(self):
        cases = (
            ("partial_missing",
             {"status": "ok", "data": {
                 "event_state": "partial",
                 "saved": [{"clause": "c1", "kind": "result", "id": "abcdef", "key": "k1"}],
                 "remaining": ["c2"],
                 "missing": [{"clause": "c3", "kind": "track", "fields": ["task_id", "description"]}],
                 "conflicts": [{"clause": "c4", "kind": "answer", "reason": "INTERNAL_DIAGNOSTIC"}],
                 "pending": [{"clause": "c5", "kind": "answer"}]}},
             "incomplete", False,
             {"saved": 1, "remaining": 1, "missing": 1, "conflicts": 1, "pending": 1}),
            ("partial_no_remaining",
             {"status": "ok", "data": {
                 "event_state": "partial",
                 "saved": [{"clause": "c1", "kind": "information"}],
                 "remaining": [], "missing": [], "conflicts": []}},
             "incomplete", False,
             {"saved": 1, "remaining": 0, "missing": 0, "conflicts": 0, "pending": 0}),
            ("handled",
             {"status": "ok", "data": {
                 "event_state": "handled",
                 "saved": [{"clause": "c1", "kind": "result", "id": "ghjkm2"}],
                 "remaining": [], "missing": [], "conflicts": []}},
             "succeeded", True,
             {"saved": 1, "remaining": 0, "missing": 0, "conflicts": 0, "pending": 0}),
        )
        async with self.session() as post:
            for name, reply, expected_status, expected_all_ok, expected_counts in cases:
                with self.subTest(case=name):
                    entries = [{"id": "res", "operation": "inbox_resolve", "arguments": {}},
                               {"id": "after", "operation": "sample_read", "arguments": {}}]
                    replies = [reply, {"status": "ok", "data": {"ok": True}}]
                    with patch.object(self.transport, "_single_result", AsyncMock(side_effect=replies)) as invoke:
                        result, text, wire = await self.call_batch(post, entries, result_detail="receipts")
                    self.assertEqual(invoke.await_count, 2)
                    self.assertFalse(result["isError"])
                    self.assertEqual(wire["operation_statuses"][0]["status"], expected_status)
                    self.assertEqual(wire["operation_statuses"][1]["status"], "succeeded")
                    self.assertEqual(wire["data"]["all_ok"], expected_all_ok)
                    res_data = wire["data"]["results"][0]["result"]["data"]
                    self.assertEqual(res_data["event_state"], reply["data"]["event_state"])
                    self.assertEqual(res_data["counts"], expected_counts)
                    self.assertNotIn("INTERNAL_DIAGNOSTIC", text)
                    if "missing" in res_data:
                        self.assertEqual(res_data["missing"], reply["data"]["missing"])
                    if "conflicts" in res_data:
                        self.assertEqual(res_data["conflicts"], [{"clause": "c4", "kind": "answer"}])

    async def test_receipts_reject_explicit_normal_timeline_before_any_entry(self):
        self.application.delays['tasks_get'] = {}
        entries = [{'id': 'first', 'operation': 'sample_read', 'arguments': {}},
                   {'id': 'task', 'operation': 'tasks_get', 'arguments': {'timeline_detail': 'normal'}}]
        with patch.object(self.transport, '_single_result', AsyncMock()) as invoke:
            result, _, wire = await self.batch(entries, result_detail='receipts')
        self.assertTrue(result['isError'])
        self.assertEqual(wire['error']['code'], 'validation_error')
        self.assertIn('result_detail=full', wire['error']['message'])
        invoke.assert_not_awaited()

    async def test_invalid_envelope_has_no_receipts(self):
        entries = [{"id": "a", "operation": "sample_read", "arguments": {}}]
        result, _, wire = await self.batch(entries * 2)
        self.assertTrue(result["isError"])
        self.assertNotIn("operation_statuses", wire)
        self.assertEqual(wire["error"]["code"], "validation_error")


class BrowserOutcomesTest(unittest.TestCase):
    def test_nonzero_exit_timeout_and_uncertain_replay_do_not_depend_on_action_id(self):
        for data, wanted in [
            ({"stdout": "x", "exit_code": 1}, {"status": "failed", "exit_code": 1, "reason": "exit_code"}),
            ({"action": {"state": "failed", "action_id": "a"}, "replayed": True}, {"status": "failed"}),
            ({"action": {"state": "pending"}, "outcome": "uncertain"},
             {"status": "uncertain", "caution": mcp_outcomes._BROWSER_CAUTION}),
            ({"stopped": {"reason": "browser_timeout", "index": 2, "not_run": 1}, "exit_code": 0},
             {"status": "uncertain", "reason": "browser_timeout", "index": 2, "not_run": 1,
              "caution": mcp_outcomes._BROWSER_CAUTION}),
        ]:
            envelope = {"status": "ok", "data": data}
            projected = mcp_outcomes.browser_command(envelope)
            self.assertEqual(projected["browser_outcome"], wanted)
            self.assertEqual(projected["data"], data)
            self.assertNotIn("browser_outcome", envelope)
        for envelope in ({"status": "ok", "data": {"exit_code": 0, "stdout": "failed"}},
                         {"status": "error", "error": {"code": "forbidden"}}):
            self.assertIs(mcp_outcomes.browser_command(envelope), envelope)

    def test_timeout_error_is_uncertain_but_a_known_refusal_is_not(self):
        timeout = {"status": "error", "error": {"code": "browser_timeout"}}
        marked = mcp_outcomes.browser_command(timeout)
        self.assertEqual(marked["status"], "error")
        self.assertEqual(marked["error"], timeout["error"])
        self.assertEqual(marked["browser_outcome"]["status"], "uncertain")
        refused = {"status": "ok", "data": {"stopped": {"reason": "browser_failed", "index": 1, "not_run": 2}}}
        refused = mcp_outcomes.browser_command(refused)
        self.assertEqual(refused["browser_outcome"]["status"], "failed")
        self.assertNotIn("caution", refused["browser_outcome"])
        requires_reconcile = {"status": "error", "error": {"code": "browser_reconcile", "retryable": True}}
        projection = mcp_outcomes.browser_command(requires_reconcile)
        self.assertEqual(projection["browser_outcome"]["status"], "uncertain")
        self.assertIn("reconcile", projection["browser_outcome"]["caution"])
        self.assertEqual(projection["error"], requires_reconcile["error"])


class BrowserWireTest(unittest.IsolatedAsyncioTestCase):
    setUp = http.GateCountTests.setUp
    session = http.GateCountTests.session
    tool = staticmethod(http.GateCountTests.tool)

    async def test_time_budget_stop_is_first_even_after_a_large_read_and_in_a_batch(self):
        data = {"results": [{"stdout": "A" * 71000, "exit_code": 0}], "exit_code": 0,
                "stopped": {"reason": "time_budget", "index": 1, "not_run": 2},
                "action": {"action_id": "b1", "state": "failed"}}
        result = {"status": "ok", "data": data}
        command = {"action": "command", "commands": [["read"], ["click", "e1"], ["click", "e2"]]}
        async def invoke(name, args, actor, request_id, timing):
            timing["operation"] = "browser_turn"
            return result
        with patch.object(self.transport, "_single_result_timed", invoke):
            async with self.session() as post:
                response = await post(self.tool("browser_turn", command))
                batch = await post(self.tool(NAME, {"operations": [
                    {"id": "b", "operation": "browser_turn", "arguments": command}]}))
                status = await post(self.tool("browser_turn", {"action": "status"}))
        payload = response.json()["result"]
        self.assertFalse(payload["isError"])
        parsed = json.loads(payload["content"][0]["text"])
        self.assertEqual(next(iter(parsed)), "browser_outcome")
        self.assertEqual(parsed["browser_outcome"], {"status": "failed", "index": 1, "not_run": 2, "reason": "time_budget"})
        self.assertEqual(parsed["status"], "ok")
        self.assertIn("result_cut", parsed)
        self.assertEqual(parsed["data"]["action"], data["action"])
        self.assertNotIn("browser_outcome", json.loads(status.json()["result"]["content"][0]["text"]))
        self.assertEqual(json.loads(batch.json()["result"]["content"][0]["text"])["operation_statuses"],
                         [{"id": "b", "status": "failed", "error_code": "time_budget"}])

    async def test_uncertain_actions_and_dispatch_include_cautions_even_when_text_is_cut(self):
        got = {"status": "ok", "data": {"results": [{"stdout": "x" * 39000, "exit_code": 0}], "exit_code": 0,
               "stopped": {"reason": "browser_failed", "index": 1, "not_run": 1, "effect_uncertain": True}}}
        async def invoke(name, arguments, actor, request_id, timing):
            timing["operation"] = "browser_turn"
            return got if arguments.get("commands") else {"status": "error", "error": {"code": "browser_timeout"}}
        from qorqut.transport.mcp import MCPTransport
        original = MCPTransport._single_result
        async def dispatch(transport, name, arguments, actor=None):
            if name == "sample":
                raise RuntimeError("fixture lost after dispatch")
            return await original(transport, name, arguments, actor)
        with patch.object(self.transport, "_single_result_timed", invoke), patch.object(MCPTransport, "_single_result", dispatch):
            async with self.session() as post:
                command = {"action": "command", "commands": [["read"], ["click", "e2"], ["click", "e3"]]}
                direct = await post(self.tool("browser_turn", command))
                batch = await post(self.tool(NAME, {"operations": [
                    {"id": "a", "operation": "browser_turn", "arguments": command},
                    {"id": "b", "operation": "browser_turn", "arguments": {"action": "command", "command": ["click", "e2"]}},
                    {"id": "c", "operation": "sample", "arguments": {}},
                    {"id": "d", "operation": "sample", "arguments": {}}], "on_non_ok": "continue"}))
        wire = json.loads(direct.json()["result"]["content"][0]["text"])
        self.assertEqual(next(iter(wire)), "browser_outcome")
        self.assertEqual(wire["browser_outcome"]["status"], "uncertain")
        self.assertIn("Inspect", wire["browser_outcome"]["caution"])
        result = batch.json()["result"]
        text = result["content"][0]["text"]
        self.assertTrue(result["isError"])
        self.assertLessEqual(len(text), 9500)
        preview = json.loads(text)
        self.assertEqual(preview["operation_statuses"], [
            {"id": "a", "status": "uncertain", "error_code": "browser_failed"},
            {"id": "b", "status": "uncertain", "error_code": "browser_timeout"},
            {"id": "c", "status": "uncertain", "error_code": "internal_error"},
            {"id": "d", "status": "not_run", "error_code": "dispatch_failed"}])
        self.assertIn("inspect the page", preview["result_cut"]["note"])
        self.assertIn("verify the effect", preview["result_cut"]["note"])

    async def test_clipped_ack_counts_and_timeline_recovery_are_visible_to_text_clients(self):
        entries = [
            {"id": "history", "operation": "tasks_get", "arguments": {}},
            {"id": "ack", "operation": "inbox_acknowledge", "arguments": {}},
            {"id": "error", "operation": "sample", "arguments": {}}]
        pending = [{"event_id": n, "reason": "an owner response stays until signoffs_submission_handle"} for n in range(100)]
        replies = [
            {"status": "ok", "data": {"task": {"id": "t1"}, "timeline": "z" * 16000}},
            {"status": "ok", "data": {"acknowledged": [], "still_pending": pending, "unavailable": [200]}},
            {"status": "error", "error": {"code": "validation_error"}}]
        with patch.object(self.transport, "_single_result", AsyncMock(side_effect=replies)):
            async with self.session() as post:
                response = await post(self.tool(NAME, {"operations": entries}))
        result = response.json()["result"]
        wire = json.loads(result["content"][0]["text"])
        self.assertTrue(result["isError"])
        self.assertLessEqual(len(result["content"][0]["text"]), 9500)
        self.assertEqual(wire["operation_statuses"][1], {"id": "ack", "status": "incomplete",
            "inbox_counts": {"acknowledged": 0, "still_pending": 100, "unavailable": 1}})
        self.assertTrue(wire["data"]["results"][0]["timeline_omitted"])
        self.assertIn("timeline_get", wire["result_cut"]["note"])
        self.assertEqual(result["structuredContent"]["data"]["results"][0]["result"], replies[0])
        self.assertEqual(result["structuredContent"]["data"]["results"][1]["result"], replies[1])
