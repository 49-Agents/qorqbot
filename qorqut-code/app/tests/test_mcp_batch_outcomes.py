"""MCP delivery of ordered receipts, including a command failure inside an ok result."""
import json
import unittest
from unittest.mock import AsyncMock, patch

from qorqut.transport import mcp_outcomes
from qorqut.transport.batches import NAME
from qorqut_operations.contracts import DomainError

import test_mcp_gate_count as http


class BatchResultsTest(unittest.IsolatedAsyncioTestCase):
    setUp = http.GateCountTests.setUp
    session = http.GateCountTests.session
    tool = staticmethod(http.GateCountTests.tool)

    async def batch(self, entries, **options):
        async with self.session() as post:
            response = await post(self.tool(NAME, {"operations": entries, **options}))
        result = response.json()["result"]
        text = result["content"][0]["text"]
        return result, text, json.loads(text)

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
