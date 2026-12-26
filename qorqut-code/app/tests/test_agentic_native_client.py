"""Native agentic helper client: get-set-up skill request parsing and Ordubashy operation_id enforcement."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from qorqut_agentic.errors import AgenticError, InvalidRequestError
from qorqut_agentic.layer import AgenticLayer

from qorqut.agentic.client import NativeClient, request_parts


SKILL_PATH = (
    Path(__file__).resolve().parents[3]
    / "qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/imported-role-skills/native/skills/get-set-up/SKILL.md"
)

MANIFEST = """schema_version: 1
id: native-test
name: Native test
description: Synthetic workflow package for native client tests.
entries:
  - {id: flow, kind: workflow, description: One step., when_to_use: Never., path: workflows/flow.yaml}
"""

FLOW = """schema_version: 1
id: flow
description: One step.
arguments: []
steps:
  - id: only
    instructions: Do the step.
"""


def _extract_indented_json(text):
    collected = []
    for line in text.splitlines():
        if collected:
            if line.startswith("    "):
                collected.append(line[4:])
                continue
            break
        if line.startswith("    {"):
            collected.append(line[4:])
    if not collected:
        raise AssertionError("No indented JSON request block found in get-set-up/SKILL.md")
    return json.loads("\n".join(collected))


class _FakeBridge:
    def __init__(self, access_payload):
        self.access_payload = access_payload

    def handle(self, message):
        method = message["method"]
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": message["id"], "result": {}}
        if method == "notifications/initialized":
            return None
        if method == "tools/call":
            params = message["params"]
            if params["name"] == "agentic_access":
                data = dict(self.access_payload(params["arguments"]["operation"], params["arguments"]))
                return {"jsonrpc": "2.0", "id": message["id"], "result": {"structuredContent": {"status": "ok", "data": data}}}
        raise AssertionError(f"Unexpected MCP call: {message}")

    def close(self):
        pass


class GetSetUpSkillRequestTests(unittest.TestCase):
    def test_shipped_get_set_up_skill_request_parses_without_error(self):
        request = _extract_indented_json(SKILL_PATH.read_text(encoding="utf-8"))
        operation, arguments, context = request_parts(request)
        self.assertEqual(operation, "workflows.start")
        self.assertEqual(arguments, {"ref": "agentic-management/get-set-up", "operation_id": "get-set-up-1"})
        self.assertEqual(context, {})
        with self.assertRaises(InvalidRequestError):
            request_parts({**request, "attention": {"task": {"type": "task", "id": "t1"}, "intent": "Getting set up"}})


class NativeClientOperationIdTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.layer = AgenticLayer.initialize(base / "tree", base / "state")
        self.layer.authoring.import_package(
            {"actor_id": "tests", "actor_kind": "host", "reason": "native client tests"},
            "native-test",
            {"files": [{"path": "agentic.yaml", "content": MANIFEST}, {"path": "workflows/flow.yaml", "content": FLOW}]},
        )
        self.workspace = base / "workspace"
        qorqut_dir = self.workspace / ".qorqut"
        qorqut_dir.mkdir(parents=True)
        self.registration_path = qorqut_dir / "registration.json"
        self.agent_id = "ordubashy-1"
        self.registration_id = "reg-1"
        self.registration_path.write_text(json.dumps({
            "schema_version": 1,
            "registration_id": self.registration_id,
            "agent_id": self.agent_id,
            "workspace": str(self.workspace),
            "service_url": "http://127.0.0.1:1/mcp",
            "credential_file": ".qorqut/credential",
        }), encoding="utf-8")

    def _client(self, *, operation_id_required=True, overrides=None):
        def payload(operation, _arguments):
            data = {
                "operation": operation,
                "actor": {"actor_id": self.agent_id, "actor_kind": "agent"},
                "selection": {"package_ids": ["native-test"], "project_id": None, "work_type": None},
                "root": str(self.layer.root),
                "state": str(self.layer.state),
                "instance_id": self.layer.instance_id,
                "can_manage": False,
                "profile_revision": 1,
                "registration_id": self.registration_id,
                "operation_id_required": operation_id_required,
            }
            if overrides:
                data.update(overrides)
            return data

        return NativeClient(self.registration_path, bridge=_FakeBridge(payload))

    def test_ordubashy_workflows_start_rejects_missing_operation_id_and_retries_once(self):
        client = self._client(operation_id_required=True)
        with self.assertRaises(InvalidRequestError):
            client.execute({"operation": "workflows.start", "arguments": {"ref": "native-test/flow"}})
        self.assertEqual(self.layer.workflows.list(actor={"actor_id": self.agent_id, "actor_kind": "agent"})["total"], 0)

        request = {"operation": "workflows.start", "arguments": {"ref": "native-test/flow", "operation_id": "start-1"}}
        first = client.execute(request)
        second = client.execute(request)
        self.assertEqual(first["run"]["run_id"], second["run"]["run_id"])
        self.assertEqual(self.layer.workflows.list(actor={"actor_id": self.agent_id, "actor_kind": "agent"})["total"], 1)

    def test_ordubashy_other_guarded_workflow_operations_require_valid_operation_id_before_dispatch(self):
        client = self._client(operation_id_required=True)
        run_id = client.execute(
            {"operation": "workflows.start", "arguments": {"ref": "native-test/flow", "operation_id": "start-1"}}
        )["run"]["run_id"]
        cases = [
            ("workflows.pause", {"run_id": run_id}),
            ("workflows.resume", {"run_id": run_id}),
            ("workflows.cancel", {"run_id": run_id}),
            ("workflows.complete_step", {"run_id": run_id, "step_id": "only"}),
        ]
        for operation, arguments in cases:
            with self.subTest(operation=operation), patch("qorqut.agentic.client.dispatch") as dispatched:
                with self.assertRaises(InvalidRequestError):
                    client.execute({"operation": operation, "arguments": arguments})
                dispatched.assert_not_called()
                self.assertFalse(client.local_effect_started)

    def test_other_agents_can_start_workflow_without_operation_id(self):
        client = self._client(operation_id_required=False)
        result = client.execute({"operation": "workflows.start", "arguments": {"ref": "native-test/flow"}})
        self.assertEqual(result["run"]["workflow_ref"], "native-test/flow")
        self.assertEqual(self.layer.workflows.list(actor={"actor_id": self.agent_id, "actor_kind": "agent"})["total"], 1)

    def test_access_and_binding_validate_operation_id_required(self):
        client = self._client(operation_id_required=True)
        bad_type = self._client(overrides={"operation_id_required": "yes"})
        with self.assertRaises(AgenticError) as raised:
            bad_type.access("workflows.start", {})
        self.assertEqual(raised.exception.code, "access_unavailable")

        first = client.access("workflows.start", {})
        other = {**first, "operation_id_required": False}
        with self.assertRaises(AgenticError) as changed:
            NativeClient._same_binding(first, other)
        self.assertEqual(changed.exception.code, "access_unavailable")


if __name__ == "__main__":
    unittest.main()
