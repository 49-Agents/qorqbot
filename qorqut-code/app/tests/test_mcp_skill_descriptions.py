"""The agent's managed skill coverage appears in its MCP tool descriptions."""
from contextlib import contextmanager
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.transport import mcp
from test_mcp_discovery_cache import View


class Registry:
    frozen = True

    def __init__(self):
        self.descriptors = {}

    def get(self, name):
        if name not in self.descriptors:
            self.descriptors[name] = SimpleNamespace(name=name, description=f"Description of {name}.",
                effect_kind="read", external_read=False, input_schema={"type": "object", "properties": {}},
                transport_only=False, alias_bindings={})
        return self.descriptors[name]


def skill(name, tokens):
    return {"name": name, "read_for": f"Work with {tokens}"}


def prefix(name):
    return f"Read the {name} skill first in this conversation; the call is refused until you do. "


class ManagedSkillDescriptions(unittest.TestCase):
    def setUp(self):
        self.view, self.registry, self.configs, self.assignments = View(), Registry(), {}, {}
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.addCleanup(self.connection.close)
        self.connection.execute("CREATE TABLE native_session_owners (agent_id TEXT PRIMARY KEY, consumer_id TEXT, "
                                "binding_json TEXT, generation INTEGER, desired_state TEXT)")
        @contextmanager
        def read():
            yield SimpleNamespace(connection=self.connection,
                                  repository=lambda name: SimpleNamespace(get=lambda key: self.assignments.get(key)))
        def resolve(principal, *, include_preparation):
            self.assertFalse(include_preparation)
            return SimpleNamespace(data=self.configs[principal.id])
        runtime = SimpleNamespace(registry=self.registry, database=SimpleNamespace(read=read),
                                  resolver=SimpleNamespace(require_agentic_view=lambda: self.view,
                                                           resolve_agent_config=resolve))
        self.transport = mcp.MCPTransport(runtime, None, None)
        coordinator = mock.patch("qorqut.management.identity.configured_ordubashy", return_value="coordinator")
        coordinator.start()
        self.addCleanup(coordinator.stop)

    def agent(self, identity, skills, *, runtime="claude-code", session_runtime=None,
              role="global-worker", tools=("personal_get",)):
        self.configs[identity] = {"agent_id": identity, "role": {"id": role}, "runtime": runtime,
                                  "skills": skills, "tools": [
            {"canonical_operation": name, "exposed_aliases": [], "available": True} for name in tools]}
        self.connection.execute("INSERT INTO native_session_owners VALUES (?, ?, ?, ?, ?)",
                                (identity, "session", json.dumps({"runtime": session_runtime or runtime}), 1, "running"))
        return SimpleNamespace(principal=SimpleNamespace(id=identity), delegation_assignment_id=None)

    def descriptions(self, agent):
        return {tool.name: tool.description for tool in self.transport._discover_tools(agent)}

    def test_unread_personal_tool_starts_with_its_skill(self):
        actor = self.agent("worker", [skill("qorqut-role-personal-record", "`personal_get`")])
        self.assertEqual(self.descriptions(actor)["personal_get"],
                         prefix("qorqut-role-personal-record") + "Description of personal_get.")

    def test_cache_keeps_different_agents_skills_separate(self):
        first = self.agent("first", [skill("skill-one", "`personal_get`")])
        second = self.agent("second", [skill("skill-two", "`personal_get`")])
        none = self.agent("none", [])
        self.assertTrue(self.descriptions(first)["personal_get"].startswith(prefix("skill-one")))
        self.assertTrue(self.descriptions(second)["personal_get"].startswith(prefix("skill-two")))
        self.assertEqual(self.descriptions(none)["personal_get"], "Description of personal_get.")
        self.assertTrue(self.descriptions(first)["personal_get"].startswith(prefix("skill-one")))

    def test_the_configured_coordinator_has_no_prefix_for_loaded_skills(self):
        skills = [skill("qorqut-role-owner-input", "`owner_tool`"),
                  skill("qorqut-role-get-set-up", "`setup_tool`"),
                  skill("qorqut-role-personal-record", "`personal_get`")]
        actor = self.agent("coordinator", skills, role="ordubashy",
                           tools=("owner_tool", "setup_tool", "personal_get"))
        descriptions = self.descriptions(actor)
        self.assertTrue(descriptions["personal_get"].startswith(prefix("qorqut-role-personal-record")))
        self.assertEqual(descriptions["owner_tool"], "Description of owner_tool.")
        self.assertEqual(descriptions["setup_tool"], "Description of setup_tool.")

    def test_the_other_client_does_not_receive_a_prefix(self):
        skills = [skill("qorqut-role-personal-record", "`personal_get`")]
        gated = self.agent("gated", skills)
        other = self.agent("other", skills, runtime="codex")
        self.assertTrue(self.descriptions(gated)["personal_get"].startswith(prefix("qorqut-role-personal-record")))
        self.assertEqual(self.descriptions(other)["personal_get"], "Description of personal_get.")

    def test_gated_session_overrides_profile_for_other_client(self):
        actor = self.agent("worker", [skill("qorqut-role-personal-record", "`personal_get`")],
                           runtime="codex", session_runtime="claude-code")
        self.assertTrue(self.descriptions(actor)["personal_get"].startswith(prefix("qorqut-role-personal-record")))

    def test_other_session_overrides_profile_for_gated_client(self):
        gated = self.agent("gated", [skill("qorqut-role-personal-record", "`personal_get`")])
        self.assertTrue(self.descriptions(gated)["personal_get"].startswith(prefix("qorqut-role-personal-record")))
        actor = self.agent("worker", [skill("qorqut-role-personal-record", "`personal_get`")],
                           runtime="claude-code", session_runtime="codex")
        self.assertEqual(self.descriptions(actor)["personal_get"], "Description of personal_get.")

    def test_missing_selected_session_keeps_the_prefix(self):
        actor = self.agent("worker", [skill("qorqut-role-personal-record", "`personal_get`")], runtime="codex")
        self.connection.execute("DELETE FROM native_session_owners WHERE agent_id=?", ("worker",))
        self.assertTrue(self.descriptions(actor)["personal_get"].startswith(prefix("qorqut-role-personal-record")))

    def test_unrecognized_session_runtime_keeps_the_prefix(self):
        actor = self.agent("worker", [skill("qorqut-role-personal-record", "`personal_get`")],
                           runtime="codex", session_runtime="unknown")
        self.assertTrue(self.descriptions(actor)["personal_get"].startswith(prefix("qorqut-role-personal-record")))

    def test_delegated_worker_uses_the_parent_session_client(self):
        actor = self.agent("parent", [skill("qorqut-role-personal-record", "`personal_get`")],
                           runtime="codex", session_runtime="claude-code")
        actor.delegation_assignment_id = "assignment"
        actor.delegation_generation = 1
        self.assignments["assignment"] = {"parent_principal_id": "parent", "execution_generation": 1,
                                           "state": "running", "allowed_operations_json": ["personal_get"]}
        self.assertTrue(self.descriptions(actor)["personal_get"].startswith(prefix("qorqut-role-personal-record")))

    def test_prefix_matching_and_the_gate_order(self):
        skills = [skill("z-skill", "`reminders_*`"), skill("a-skill", "`reminders_list`")]
        actor = self.agent("worker", skills, tools=("reminders_list", "reminder"))
        descriptions = self.descriptions(actor)
        self.assertTrue(descriptions["reminders_list"].startswith(prefix("a-skill")))
        self.assertEqual(descriptions["reminder"], "Description of reminder.")

    def test_listing_does_not_read_skill_files(self):
        actor = self.agent("worker", [skill("qorqut-role-personal-record", "`personal_get`")])
        with mock.patch("pathlib.Path.read_text", side_effect=AssertionError("read skill files")), \
             mock.patch("pathlib.Path.read_bytes", side_effect=AssertionError("read skill files")):
            description = self.descriptions(actor)["personal_get"]
        self.assertTrue(description.startswith(prefix("qorqut-role-personal-record")))


if __name__ == "__main__":
    unittest.main()
