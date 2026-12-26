"""AGENTS.md must come out byte-identical when the same agent is prepared again and its configuration did not change:
after every idle close and resume the client compares the file and re-sends the whole of it when one byte moved
(tens of thousands of tokens for Ordubashy). Live state that varies between preparations — today the startup briefing inside the
context — must fail here before it quietly costs a re-sent file on every resume."""
import json
import sys
from uuid import uuid4
import unittest

import test_start_file
from test_start_file import AGENT, FACTS, RULES

from qorqut.bootstrap import preparation


class AgentsMdStability(test_start_file.StartFile):
    def agents_bytes(self, role="ordubashy", **changes):
        """The prepared AGENTS.md as the bytes the client compares and re-sends."""
        self.data["role"] = {"id": role}
        self.data.update(changes)
        return preparation.build_projection(self.resolver, self.config, registration_id="reg-1",
                                            endpoint="http://127.0.0.1:1096", interpreter=sys.executable).files["AGENTS.md"]

    def test_agents_md_is_byte_identical_when_only_live_state_changed(self):
        for role, coordinator in (("ordubashy", AGENT), ("worker", str(uuid4()))):
            with self.subTest(role=role):
                self.coordinator = coordinator
                self.data["tools"] = [{"canonical_operation": "inbox_list", "available": True, "exposed_aliases": []}]
                live = {"tasks": [{"id": "task-1", "status": "todo"}], "clock": "10:00", "next_cursor": "first",
                        "context_hash": "first", "peers": [{"state": "running", "last_seen": "10:00"}],
                        "management_intake": [{"id": "request-1", "status": "pending"}]}
                self.resolver.start_briefing = lambda principal, data: {"rendered": json.dumps(live), "compact": True}
                first = self.agents_bytes(role=role)
                live.update(tasks=[{"id": "task-2", "status": "done"}], clock="11:00", next_cursor="second",
                            context_hash="second", peers=[{"state": "asleep", "last_seen": "11:00"}],
                            management_intake=[{"id": "request-2", "status": "resolved"}])
                second = self.agents_bytes(role=role)
                self.assertEqual(first, second)

    def test_agents_md_still_changes_when_the_configuration_changes(self):
        self.data["tools"] = [{"canonical_operation": "inbox_list", "available": True, "exposed_aliases": []}]
        self.resolver.start_briefing = lambda principal, data: {"rendered": "## Startup inventory\nOpen work.", "compact": True}
        first = self.agents_bytes()
        newer = "# Qorqut Configuration c2\n## Identity And Assignment\nYou now work on something else."
        second = self.agents_bytes(mandatory_context={"rendered": "", "instructions": RULES, "context": newer})
        self.assertNotEqual(first, second)
        self.assertIn(newer.encode(), second)
        self.assertNotIn(FACTS.encode(), second)

    def test_agents_md_changes_when_a_managed_rule_changes(self):
        first = self.agents_bytes()
        newer_rules = RULES + "\nCheck the policy before sending."
        second = self.agents_bytes(mandatory_context={"rendered": newer_rules + "\n\n" + FACTS,
                                                       "instructions": newer_rules, "context": FACTS})
        self.assertNotEqual(first, second)
        self.assertIn(newer_rules.encode(), second)


# StartFile's own tests already run under test_start_file.py; discovery must not collect them a second time here. An
# inherited test method cannot be deleted from a subclass, so each is shadowed with a non-callable, which unittest skips.
for _inherited in [name for name in vars(test_start_file.StartFile) if name.startswith("test")]:
    setattr(AgentsMdStability, _inherited, None)


if __name__ == "__main__":
    unittest.main()
