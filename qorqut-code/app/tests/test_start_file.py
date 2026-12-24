"""AGENTS.md is the one start file of both clients, composed at preparation from the configuration and the skill files being
written; CLAUDE.md is its own paragraph and the inbox guidance, and imports it.

The resolver and the agent configuration are the small stand-ins of ``test_preparation_modes``; the runtime instructions
are the packaged ones, and every path is a temporary folder."""
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import uuid4

from qorqut.agentic import text
from qorqut.agents import role_workflow
from qorqut.bootstrap import preparation
from qorqut.catalog.packages import content_hash
from qorqut_agentic.behavior import instructions as policy
from qorqut_agentic.behavior import workspace
from qorqut_operations.contracts import DomainError

from test_preparation_modes import Fixture as PreparationFixture

INSTRUCTIONS = (Path(__file__).resolve().parents[3]
                / "qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/runtime-instructions")
# The fixture stands in for ``documents``; this test composes the real one.
DOCUMENTS = workspace.documents
AGENT = str(uuid4())
RULES = "## Core Working Rules\nManaged rule text."
FACTS = "# Qorqut Configuration c1\n## Identity And Assignment\nYou are the test agent."
NOTE = "Inbox: nothing needs to be started."
FIRST = "FIRST CONVERSATION: welcome the owner."
ON_DEMAND = "qorqut-role-reminders"


def skill(name, body, read_for=None):
    front = f"---\nname: {name}\ndescription: Work that uses {name}.\n" + (f"read_for: {read_for}\n" if read_for else "")
    return (front + f"---\n{body}\n").encode()


def skill_files():
    files = {}
    for name in (*policy.ALWAYS_SKILLS, *policy.FIRST_CONVERSATION_SKILLS):
        files[name] = skill(name, f"BODY of {name}", f"Work of {name}")
    files[ON_DEMAND] = skill(ON_DEMAND, f"BODY of {ON_DEMAND}", "Reminders (`reminders_*`)")
    return {f"{directory}/{name}/SKILL.md": body for name, body in files.items() for directory in policy.SKILL_ROOTS.values()}


class StartFile(PreparationFixture):
    def setUp(self):
        super().setUp()
        self.instructions = policy.from_catalog(lambda path: (INSTRUCTIONS / path).read_text(encoding="utf-8"))
        view = SimpleNamespace(runtime_instructions=lambda: self.instructions)
        self.resolver.require_agentic_view = lambda: view
        self.data.update(agent_id=AGENT, inbox_session_note=NOTE,
                         mandatory_context={"rendered": RULES + "\n\n" + FACTS, "instructions": RULES, "context": FACTS})
        self.files = skill_files()
        self.coordinator = AGENT
        for target, replacement in (
                ("qorqut_agentic.behavior.workspace.documents", DOCUMENTS),
                ("qorqut.bootstrap.preparation.skill_projection", lambda resolver, data: (dict(self.files), {})),
                ("qorqut.management.identity.configured_ordubashy", lambda uow: self.coordinator)):
            patch = mock.patch(target, replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def agents(self, role="ordubashy", **changes):
        self.data["role"] = {"id": role}
        self.data.update(changes)
        return preparation.build_projection(self.resolver, self.config, registration_id="reg-1",
                                            endpoint="http://127.0.0.1:1096", interpreter=sys.executable).files["AGENTS.md"].decode()

    def test_ordubashys_agents_md_holds_the_rules_once_then_the_context_the_skills_and_the_discovery_list(self):
        core = self.instructions.render("ordubashy-core")
        self.data["mandatory_context"] = {"rendered": "", "instructions": "## Core Working Rules\n" + core, "context": FACTS}
        agents = self.agents()
        self.assertEqual(agents.count(core), 1)
        self.assertEqual(agents.count(FACTS), 1)
        for name in policy.ALWAYS_SKILLS:
            self.assertEqual(agents.count(f"BODY of {name}"), 1, name)
            self.assertIn(f'<skill name="{name}" path=".claude/skills/{name}/SKILL.md (Claude Code) or '
                          f'.agents/skills/{name}/SKILL.md (Codex)">', agents)
        self.assertEqual(agents.count(self.instructions.render("skills-header")), 1)
        self.assertEqual(agents.count("# Skills to read first"), 1)
        self.assertIn(f"- Reminders (`reminders_*`): read {ON_DEMAND}.", agents)
        self.assertIn("- Work of qorqut-role-get-set-up: read qorqut-role-get-set-up.", agents)
        self.assertNotIn(f"BODY of {ON_DEMAND}", agents)
        self.assertNotIn("BODY of qorqut-role-get-set-up", agents)
        self.assertNotIn("read role.", agents)
        order = [agents.index(part) for part in ("Prepared Agent:", core, "# Qorqut Configuration c1",
                                                 "# Always-loaded skills", "# Skills to read first")]
        self.assertEqual(order, sorted(order))

    def test_a_workers_agents_md_holds_its_rules_and_context_and_no_coordinator_rules(self):
        self.coordinator = str(uuid4())
        agents = self.agents(role="worker")
        self.assertEqual(agents.count(RULES), 1)
        self.assertEqual(agents.count(FACTS), 1)
        for part in ("# Always-loaded skills", "BODY of qorqut-role-owner-input", "Operational delegation",
                     self.instructions.render("workspace-global-coordination").strip()):
            self.assertNotIn(part, agents)
        # What a worker does not load in full it is told to read before the work: every installed skill.
        self.assertEqual(agents.count("# Skills to read first"), 1)
        self.assertIn("read qorqut-role-owner-input.", agents)

    def test_claude_md_imports_agents_md_and_holds_nothing_else_of_the_start_text(self):
        for role, coordinator in (("ordubashy", AGENT), ("worker", str(uuid4()))):
            with self.subTest(role=role):
                self.coordinator = coordinator
                self.agents(role=role)
                files = preparation.build_projection(self.resolver, self.config, registration_id="reg-1",
                                                     endpoint="http://127.0.0.1:1096", interpreter=sys.executable).files
                claude = files["CLAUDE.md"].decode()
                self.assertIn("\n@AGENTS.md\n", claude)
                self.assertEqual(claude.count("@"), 1)
                for part in ("startup-instructions", "Prepared Agent:", "Managed rule text.", "Always-loaded skills",
                             "Skills to read first", "Operational delegation"):
                    self.assertNotIn(part, claude)
                self.assertIn("Prepared Agent:", files["AGENTS.md"].decode())
                self.assertLess(len(claude), 1000)

    def real_work_loop(self):
        """The packaged work loop text instead of the fixture's one-word stand-in for every rendered instruction."""
        patch = mock.patch("qorqut.agentic.text.render", lambda view, source, path, **values: text.bundled(source, path, **values))
        patch.start()
        self.addCleanup(patch.stop)

    def test_agents_md_ends_with_the_work_loop_section_once_for_both_roles(self):
        self.real_work_loop()
        for role, coordinator in (("ordubashy", AGENT), ("worker", str(uuid4()))):
            with self.subTest(role=role):
                self.coordinator = coordinator
                agents = self.agents(role=role)
                loop = role_workflow.work_loop(None, ordubashy=role == "ordubashy")
                self.assertEqual(agents.count("# Work loop"), 1)
                self.assertTrue(agents.endswith(loop), "the work loop is the last section, after the skill discovery list")
                self.assertEqual(agents.count(loop), 1)
                self.assertLess(agents.index("# Skills to read first"), agents.index("# Work loop"))
                # The rules hold no second copy: the fixture's rules and the managed ones carry no work loop section.
                self.assertNotIn("Role Work Loop", agents)
                flat = " ".join(agents.split())
                self.assertEqual(flat.count("This work loop applies from the start of every conversation and after a handoff opening."), 1)

    def test_the_work_loop_for_ordubashy_leaves_out_what_is_addressed_to_the_other_agents(self):
        self.real_work_loop()
        self.coordinator = AGENT
        his = self.agents(role="ordubashy")
        self.assertNotIn("other than Ordubashy", his.split("# Work loop")[1])
        self.coordinator = str(uuid4())
        worker = self.agents(role="worker")
        self.assertIn("For agents other than Ordubashy", worker.split("# Work loop")[1])
        self.assertIn("agent_work_update", worker.split("# Work loop")[1])
        self.assertNotIn("agent_work_update", his.split("# Work loop")[1])

    def test_a_retired_role_skill_is_not_listed_as_a_skill_an_owner_added(self):
        for root in policy.SKILL_ROOTS.values():
            path = self.workspace / root / "role"
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text("---\nname: role\ndescription: Start or resume work.\n---\nOld body\n")
        self.data["workspace"] = str(self.workspace)
        agents = self.agents()
        self.assertNotIn("read role.", agents)

    def test_both_clients_are_named_where_a_client_command_is_meant(self):
        agents = self.agents()
        self.assertIn("Your work loop is the last section of this file and applies from the start of every conversation.", agents)
        self.assertNotIn("/role", agents)
        self.assertNotIn("$role", agents)
        self.assertIn("with the Skill tool in Claude Code, or by opening `.agents/skills/<name>/SKILL.md` in Codex", agents)
        for gone in ("startup-instructions", "startup-context", "startup-skills", "kept current by the session hook"):
            self.assertNotIn(gone, agents)

    def test_while_the_owner_is_new_agents_md_carries_neither_the_line_nor_the_get_set_up_skill_and_does_not_list_it(self):
        self.resolver.management = SimpleNamespace(first_conversation=lambda principal: "  " + FIRST + "  ")
        agents = self.agents()
        self.assertNotIn(FIRST, agents)
        self.assertNotIn("BODY of qorqut-role-get-set-up", agents)
        self.assertNotIn("read qorqut-role-get-set-up.", agents)
        self.assertIn("read qorqut-role-reminders.", agents)
        # Once the owner has written to him, the skill is listed like the others the start does not load.
        self.resolver.management = SimpleNamespace(first_conversation=lambda principal: "")
        later = self.agents()
        self.assertNotIn(FIRST, later)
        self.assertNotIn("BODY of qorqut-role-get-set-up", later)
        self.assertIn("read qorqut-role-get-set-up.", later)

    def test_skills_an_owner_added_by_hand_are_listed_after_the_managed_ones_each_once(self):
        def add(directory, name, text):
            folder = self.workspace / directory / name
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_bytes(text if isinstance(text, bytes) else text.encode())
        mine = "---\nname: my-own\ndescription: Mine.\nread_for: Filing my receipts\n---\nBody\n"
        add(".claude/skills", "my-own", mine)
        add(".agents/skills", "my-own", mine.replace("Filing my receipts", "Another phrase"))
        add(".agents/skills", "codex-only", "---\nname: codex-only\ndescription: Only for Codex. More text.\n---\n")
        add(".claude/skills", "no-front-matter", "Just text.\n")
        add(".claude/skills", "unreadable", b"\xff\xfe not text")
        add(".claude/skills", "qorqut-removed-by-this-preparation", "---\nname: qorqut-removed\ndescription: Old.\n---\n")
        (self.workspace / ".claude/skills/no-skill-file").mkdir()
        agents = self.agents()
        self.assertEqual(agents.count("read my-own."), 1)
        self.assertEqual(agents.count("read codex-only."), 1)
        self.assertIn("- Filing my receipts: read my-own.", agents)
        self.assertIn("- Only for Codex: read codex-only.", agents)
        for name in ("no-front-matter", "unreadable", "qorqut-removed-by-this-preparation", "no-skill-file"):
            self.assertNotIn(name, agents.split("# Skills to read first")[1])
        discovery = agents.split("# Skills to read first")[1]
        self.assertLess(discovery.index(f"read {ON_DEMAND}."), discovery.index("read my-own."))
        self.assertLess(discovery.index("read my-own."), discovery.index("read codex-only."))
        # The same section as a managed skill's: one line each, and not a body.
        self.assertNotIn("Body", agents.split("# Skills to read first")[1])

    def test_the_inbox_note_and_the_briefing_are_part_of_the_context(self):
        self.resolver.start_briefing = lambda principal, data: {"rendered": "## Startup inventory\nOpen work.", "compact": True}
        self.data["tools"] = [{"canonical_operation": "inbox_list", "available": True, "exposed_aliases": []}]
        agents = self.agents()
        self.assertEqual(agents.count(NOTE), 1)
        order = [agents.index(part) for part in (RULES, NOTE, FACTS, "## Startup inventory\nOpen work.", "# Always-loaded skills")]
        self.assertEqual(order, sorted(order))
        self.data["tools"] = []
        self.assertNotIn(NOTE, self.agents())

    def test_a_compact_briefing_that_would_pass_the_budget_is_left_out_and_a_failing_one_does_not_stop_preparation(self):
        self.resolver.start_briefing = lambda principal, data: {"rendered": "## Startup inventory\nOpen work.", "compact": True}
        with mock.patch.object(policy, "BOOTSTRAP_BUDGET", 10):
            self.assertNotIn("Open work.", self.agents())

        def fail(principal, data):
            raise DomainError("context_unavailable", "Working context is unavailable")
        self.resolver.start_briefing = fail
        self.assertEqual(self.agents().count(FACTS), 1)

    def test_preparing_again_refreshes_the_context_in_agents_md(self):
        first = self.agents()
        self.assertIn(FACTS, first)
        newer = "# Qorqut Configuration c2\n## Identity And Assignment\nYou now work on something else."
        second = self.agents(mandatory_context={"rendered": "", "instructions": RULES, "context": newer})
        self.assertIn(newer, second)
        self.assertNotIn("You are the test agent.", second)

    def test_an_agents_md_over_what_codex_reads_is_refused_in_plain_words(self):
        with mock.patch("qorqut.managed_runtime.clients.CODEX_PROJECT_DOC_MAX_BYTES", 1000):
            with self.assertRaises(DomainError) as caught:
                self.agents()
        self.assertEqual(caught.exception.code, "preparation_error")
        self.assertIn("AGENTS.md would be", caught.exception.message)
        self.assertIn("more than the 1,000 bytes Codex reads from it", caught.exception.message)
        self.assertGreater(caught.exception.details["bytes"], 1000)
        self.assertEqual(caught.exception.details["limit"], 1000)

    def test_the_projection_keeps_agents_md_for_both_clients_and_notices_a_changed_copy(self):
        self.assertIsNone(preparation.file_runtime("AGENTS.md"))
        self.assertEqual(preparation.file_runtime("CLAUDE.md"), "claude-code")
        self.assertEqual(preparation.file_runtime(".qorqut/codex-hook"), "codex")
        agents = self.agents().encode()
        projection = {"files": {"AGENTS.md": content_hash(agents)}}
        (self.workspace / "AGENTS.md").write_bytes(agents)
        for runtime in ("claude-code", "codex"):
            self.assertEqual(preparation.inspect_projection(self.workspace, projection, runtime=runtime), [])
        (self.workspace / "AGENTS.md").write_bytes(agents + b"\nEdited.")
        for runtime in ("claude-code", "codex"):
            self.assertEqual(preparation.inspect_projection(self.workspace, projection, runtime=runtime), ["AGENTS.md"])


if __name__ == "__main__":
    unittest.main()
