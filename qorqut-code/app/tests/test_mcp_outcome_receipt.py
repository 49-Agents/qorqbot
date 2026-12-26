"""Outcome reports keep one full item on the wire, not one whole Task per write."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace as NS
from unittest.mock import patch
from uuid import uuid4

from mcp import types
from qorqut.browser.operations import register_browser_operation
from qorqut.transport import mcp, mcp_presentation as presentation
from qorqut_operations.application import batches
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError
from task_harness import Caller, Harness

REPORT = "tasks_outcome_report"
FUTURE = "2099-01-01T00:00:00.000000Z"


class OutcomeReceiptTests(Harness):
    def setUp(self):
        super().setUp()
        runtime = NS(database=self.db, registry=self.registry, application=self.app, resolver=NS(
            require_agentic_view=lambda: NS(runtime_instructions=lambda: NS(render=lambda key, **kwargs: key))))
        self.client = mcp.MCPTransport(runtime, None, None, caller=Caller(self.contexts))

    def call(self, operation, arguments, who=None):
        actor = NS(principal=self.contexts[who or self.lead].principal)
        return asyncio.run(self.client._single_result(operation, arguments, actor))

    def sdk(self, name, arguments):
        request = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
        payload = asyncio.run(self.client.server.request_handlers[types.CallToolRequest](request)).root
        return payload.isError, json.loads(payload.content[0].text)

    def add_sdk_operations(self, *, browser=None):
        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        registry.register(batches.descriptor())
        if browser:
            register_browser_operation(NS(registry=registry))
            self.client.runtime.browser_access = NS(tool=browser)
        registry.freeze()
        self.app.registry = self.client.runtime.registry = registry
        actor = NS(principal=self.contexts[self.worker].principal)
        self.client._request_actor = lambda **kwargs: actor
        self.client.runtime.require_authority = lambda: None
        async def authorize():
            return actor
        self.client._authorize_batch = authorize

    def add(self, task, key):
        updated = self.ok(self.invoke(self.lead, "tasks_outcome_add", dict(task_id=task["id"], outcome_key=key,
            description="Verify " + key, source_ref="submission:owner/report#" + key, evidence_key="provider:shared",
            evidence_requirement="Inspect the record for " + key, next_actor_id=self.worker, next_check_at=FUTURE),
            task["project_id"]))
        return next(o for o in updated["outcomes"] if o["outcome_key"] == key)

    def test_public_id_report_full_replay_and_followup_read(self):
        blocker = self.task(self.alpha, title="Approve budget")
        task = self.task(self.alpha, blocked_by=[blocker["id"]])
        for key in ("payment", "billing", "receipt"):
            self.add(task, key)
        props = mcp.tool_schema(self.registry, REPORT)["properties"]
        self.assertEqual(props["response_detail"]["default"], "compact")
        public = self.call("tasks_get", {"task_id": task["id"], "response_detail": "full"})["data"]["task"]
        item = public["outcomes"][-1]
        self.assertEqual(len(item["id"]), 6)
        arguments = dict(task_id=public["id"], outcome_id=item["id"].upper(), evidence_key=item["evidence_key"],
            expected_outcome_revision=item["revision"], reference="provider-readback:receipt", label="verified",
            idempotency_key=str(uuid4()))
        compact = self.call(REPORT, arguments)
        self.assertEqual(compact["status"], "ok", compact)
        receipt = compact["data"]["task"]
        full = self.call(REPORT, {**arguments, "response_detail": "full"})["data"]["task"]
        self.assertIn("notes", full)
        self.assertNotIn("notes", receipt)
        self.assertNotIn("next_read", receipt)
        for key in ("id", "status", "revision", "blocked_by", "blockers", "unresolved_blockers"):
            self.assertEqual(receipt[key], full[key])
        self.assertEqual(receipt["work_status"], full.get("work_status") or full["status"])
        reported, *siblings = receipt["outcomes"]
        stored = next(o for o in full["outcomes"] if o["id"] == item["id"])
        self.assertEqual(reported, {key: stored[key] for key in reported})
        self.assertEqual(reported["revision"], item["revision"] + 1)
        # The caller has just sent these; the receipt does not send them back.
        self.assertFalse({"evidence_reference", "evidence_label", "evidence_key", "description"} & reported.keys())
        self.assertEqual(reported["state"], "satisfied")
        self.assertIsNone(reported["next_check_at"])
        self.assertEqual(siblings, [{key: o[key] for key in ("id", "revision", "state")}
                                    for o in full["outcomes"] if o["id"] != item["id"]])
        reread = self.call("tasks_get", {"task_id": public["id"], "response_detail": "full",
                                         "include_settled_outcomes": True})["data"]["task"]
        self.assertEqual(reread["outcomes"], full["outcomes"])
        # Even when presentation cannot map the id, a successful replay stays successful and retains all evidence.
        with patch.object(mcp, "written_outcome", side_effect=RuntimeError), self.assertLogs(mcp.logger, "ERROR"):
            fallback = self.call(REPORT, arguments)
        self.assertEqual(fallback["status"], "ok")
        self.assertEqual(fallback["data"]["task"]["outcomes"], full["outcomes"])
        self.assertEqual(len(self.rows("SELECT * FROM task_outcome_evidence")), 1)

    def test_internal_id_worker_blocker_and_stale_revision(self):
        task = self.task(None)
        item = self.add(task, "payment")
        arguments = dict(task_id=task["id"], outcome_id=item["id"], expected_outcome_revision=item["revision"],
            evidence_key=item["evidence_key"], reference="Not yet confirmed", label="worker_reported",
            next_actor_id=self.worker, next_check_at=FUTURE, blocker="Awaiting receipt", idempotency_key=str(uuid4()))
        result = self.call(REPORT, arguments, self.worker)
        self.assertEqual(result["status"], "ok", result)
        receipt = result["data"]["task"]
        reported, = receipt["outcomes"]
        self.assertEqual(reported["state"], "blocked")
        self.assertEqual((reported["blocker"], reported["next_check_at"]), (arguments["blocker"], FUTURE))
        self.assertEqual(receipt["status"], "open")
        refused = self.call(REPORT, {**arguments, "idempotency_key": str(uuid4())}, self.worker)
        self.assertEqual(refused["error"]["code"], "revision_conflict")
        self.assertEqual(refused["error"]["current_revision"], reported["revision"])
        self.assertNotIn("response_detail", refused)
        self.assertEqual(len(self.rows("SELECT * FROM task_outcome_evidence")), 1)

    def test_report_validation_names_real_arguments(self):
        task = self.task(None)
        item = self.add(task, "payment")
        args = dict(task_id=task["id"], outcome_id=item["id"], expected_outcome_revision=item["revision"],
                    evidence_key="wrong", reference="Awaiting receipt", label="worker_reported",
                    idempotency_key=str(uuid4()))
        wrong = self.call(REPORT, args, self.worker)["error"]
        self.assertEqual(wrong["code"], "validation_error")
        self.assertIn("evidence_key", wrong["message"])
        missing = self.call(REPORT, {**args, "evidence_key": item["evidence_key"],
                                     "idempotency_key": str(uuid4())}, self.worker)["error"]
        self.assertEqual(missing["code"], "validation_error")
        self.assertIn("next_actor_id", missing["message"])
        self.assertIn("next_check_at", missing["message"])

    def test_after_commit_projection_failure_returns_success_without_redoing_the_write(self):
        task = self.task(None)
        item = self.add(task, "payment")
        args = dict(task_id=task["id"], outcome_id=item["id"], expected_outcome_revision=item["revision"],
            evidence_key=item["evidence_key"], reference="Authorized evidence", label="worker_reported",
            next_actor_id=self.worker, next_check_at=FUTURE, idempotency_key=str(uuid4()))
        with patch.object(presentation, "present", side_effect=RuntimeError("fixture projection unavailable")), \
                self.assertLogs(mcp.logger, "ERROR"):
            fallback = self.call(REPORT, args, self.worker)
        self.assertEqual(fallback["status"], "ok", fallback)
        self.assertIn("original result", " ".join(fallback["warnings"]))
        self.assertEqual(fallback["data"]["task"]["outcomes"][0]["evidence_reference"], args["reference"])
        self.assertEqual(len(self.rows("SELECT * FROM task_outcome_evidence")), 1)
        replay = self.call(REPORT, args, self.worker)
        self.assertEqual(replay["status"], "ok", replay)
        self.assertEqual(len(self.rows("SELECT * FROM task_outcome_evidence")), 1)

    def test_write_without_returned_receipt_is_uncertain_and_same_key_replays(self):
        task = self.task(None)
        item = self.add(task, "payment")
        args = dict(task_id=task["id"], outcome_id=item["id"], expected_outcome_revision=item["revision"],
            evidence_key=item["evidence_key"], reference="Authorized evidence", label="worker_reported",
            next_actor_id=self.worker, next_check_at=FUTURE, idempotency_key=str(uuid4()))
        invoke = self.app.invoke
        def lost_receipt(*a, **kw):
            invoke(*a, **kw)
            raise RuntimeError("fixture lost already committed receipt")
        self.add_sdk_operations()
        with patch.object(self.app, "invoke", side_effect=lost_receipt), self.assertLogs(mcp.logger, "ERROR"):
            is_error, envelope = self.sdk("operations_batch", {"operations": [
                {"id": "report", "operation": REPORT, "arguments": args},
                {"id": "read", "operation": "tasks_get", "arguments": {"task_id": task["id"]}}]})
        self.assertTrue(is_error)
        self.assertEqual(envelope["operation_statuses"], [
            {"id": "report", "status": "uncertain", "error_code": "internal_error"},
            {"id": "read", "status": "not_run", "error_code": "operation_error"}])
        unknown = envelope["data"]["results"][0]["result"]
        self.assertEqual(unknown["status"], "error")
        self.assertEqual(unknown["error"]["code"], "internal_error")
        self.assertTrue(unknown["error"]["details"]["effect_uncertain"])
        self.assertFalse(unknown["error"]["retryable"])
        self.assertIn("Verify its effect", unknown["error"]["message"])
        self.assertEqual(len(self.rows("SELECT * FROM task_outcome_evidence")), 1)
        replay = self.call(REPORT, args, self.worker)
        self.assertEqual(replay["status"], "ok", replay)
        self.assertEqual(len(self.rows("SELECT * FROM task_outcome_evidence")), 1)

    def test_browser_command_after_dispatch_exception_and_unsettled_intent_are_uncertain(self):
        attempts = []
        def browser(actor, action, args):
            word = args["command"][0]
            if word == "read":
                raise DomainError("browser_not_ready", "Cannot start; no page command ran")
            attempts.append(word)
            if word == "click":
                raise OSError("fixture transport closed after page command")
            raise DomainError("browser_reconcile", "Existing browser intent may have applied", retryable=True)
        self.add_sdk_operations(browser=browser)
        with self.assertLogs(mcp.logger, "ERROR"):
            is_error, unknown = self.sdk("browser_turn", {"action": "command", "command": ["click", "e1"]})
        self.assertTrue(is_error)
        self.assertEqual(next(iter(unknown)), "browser_outcome")
        self.assertEqual(unknown["browser_outcome"]["status"], "uncertain")
        self.assertIn("Inspect the page", unknown["browser_outcome"]["caution"])
        self.assertFalse(unknown["error"]["retryable"])
        is_error, unsettled = self.sdk("browser_turn", {"action": "command", "command": ["fill", "e1", "x"]})
        self.assertTrue(is_error)
        self.assertEqual(unsettled["error"]["code"], "browser_reconcile")
        self.assertEqual(unsettled["browser_outcome"]["status"], "uncertain")
        self.assertIn("reconcile", unsettled["browser_outcome"]["caution"])
        is_error, refusal = self.sdk("browser_turn", {"action": "command", "command": ["read"]})
        self.assertTrue(is_error)
        self.assertEqual(refusal["error"]["code"], "browser_not_ready")
        self.assertNotIn("browser_outcome", refusal)
        self.assertEqual(attempts, ["click", "fill"])

    def test_diagnostics_are_not_projected_away_or_mutated(self):
        diagnostic = {"reason": "Follow up", "details": None}
        value = {"status": "ok", "warnings": [diagnostic], "data": {"error": diagnostic, "task": {
            "id": "t", "status": "open", "revision": 2, "warnings": [diagnostic], "notes": ["history"],
            "outcomes": [{"id": "one", "revision": 3, "state": "open", "errors": [diagnostic]},
                         {"id": "two", "revision": 3, "state": "blocked", "evidence_reference": "receipt"}]}}}
        before = deepcopy(value)
        result = presentation.present(REPORT, value, "text", arguments={"outcome_id": "two"})
        self.assertEqual(result["warnings"], [diagnostic])
        self.assertEqual(result["data"]["error"], diagnostic)
        self.assertEqual(result["data"]["task"]["warnings"], [diagnostic])
        self.assertEqual(result["data"]["task"]["outcomes"][1]["errors"], [diagnostic])
        self.assertEqual(presentation.present(REPORT, value, "full"), before)
        # A result we cannot match must not guess the changed item or drop its evidence.
        self.assertEqual(presentation.present(REPORT, value)["data"], before["data"])
        self.assertEqual(value, before)

    def test_wire_limit_cannot_drop_the_reported_item_with_the_tail(self):
        rows = [{"id": str(i), "state": "open", "revision": 1} for i in range(1200)]
        rows[-1].update(state="satisfied", evidence_reference="provider-readback:receipt")
        value = {"status": "ok", "data": {"task": {"id": "t", "status": "open", "revision": 1, "outcomes": rows}}}
        compact = presentation.present(REPORT, value, arguments={"outcome_id": rows[-1]["id"]})
        bounded, notice = presentation.bound(compact)
        self.assertEqual(notice["lists"][0]["path"], "data.task.outcomes")
        self.assertEqual(bounded["data"]["task"]["outcomes"][0], rows[-1])
