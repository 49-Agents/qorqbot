"""The work loop is one text, the last section of AGENTS.md; Ordubashy's copy carries nothing addressed to the other agents, and no
skill, rules section or command holds a second copy."""
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.agentic import text
from qorqut.agents import cleanup_workflow, role_workflow
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.bootstrap import preparation
from qorqut_agentic.behavior import composition, workspace

SOURCE = "app/qorqut/agentic/assets/role-workflow.md"
TEXT = text.bundled("host", SOURCE)


class Instructions:
    def render(self, name, **values):
        return f"<{name}>\n"


def paragraphs(text):
    return re.split(r"\n{2,}", text)


class RoleTextForOrdubashy(unittest.TestCase):
    def test_paragraphs_for_the_other_agents_are_left_out_and_nothing_else_changes(self):
        his = role_workflow.for_ordubashy(TEXT)
        dropped = [block for block in paragraphs(TEXT) if block not in paragraphs(his)]
        self.assertGreater(len(dropped), 3)
        self.assertTrue(all(role_workflow.NOT_FOR_ORDUBASHY.match(block) for block in dropped))
        self.assertNotIn("other than Ordubashy", his)
        for old_procedure in ("agent_work_update", "expected_work_revision", "items_replacement_safe"):
            self.assertIn(old_procedure, TEXT)
            self.assertNotIn(old_procedure, his)
        self.assertEqual([block for block in paragraphs(TEXT) if block not in dropped], paragraphs(his))

    def test_every_sentence_for_the_other_agents_opens_its_own_paragraph(self):
        # A sentence addressed to the other agents inside a shared paragraph would stay in his copy.
        self.assertEqual(len(re.findall(r"other than Ordubashy", TEXT)),
                         sum(bool(re.match(r"(?:For agents|Agents) other than Ordubashy", block)) for block in paragraphs(TEXT)))

    def test_text_without_such_paragraphs_is_returned_as_it_is(self):
        sample = "One.\n\nTwo mentions agents other than Ordubashy inside.\n\n\nThree.\n"
        self.assertEqual(role_workflow.for_ordubashy(sample), sample)

    def test_closing_a_task_names_result_everywhere(self):
        self.assertNotIn("tasks_complete(note=", TEXT)
        self.assertIn("tasks_complete(result=", TEXT)

    def test_no_sentence_tells_an_agent_to_run_or_recover_with_a_role_command(self):
        for command in ("/role", "$role", "role procedure", "built-in role"):
            self.assertNotIn(command, TEXT)
        self.assertIn("applies from the start of every conversation and after a handoff opening", " ".join(TEXT.split()))

    def test_the_first_conversation_welcome_comes_before_the_work_loop(self):
        self.assertIn("When the start hook gives a FIRST CONVERSATION or FIRST MESSAGE line, follow it first; "
                      "the work loop begins after the welcome.", " ".join(TEXT.split()))

    def test_the_work_loop_is_a_heading_and_the_one_text_for_a_worker_and_the_text_without_worker_paragraphs_for_ordubashy(self):
        with mock.patch("qorqut.agentic.text.render", lambda view, source, path, **values: text.bundled(source, path, **values)):
            worker = role_workflow.work_loop(object(), ordubashy=False)
            his = role_workflow.work_loop(object(), ordubashy=True)
        self.assertEqual(worker, "# Work loop\n" + TEXT.strip())
        self.assertEqual(his, "# Work loop\n" + role_workflow.for_ordubashy(TEXT).strip())
        self.assertEqual(worker.count("# Work loop"), 1)


class OneCopy(unittest.TestCase):
    def test_the_managed_rules_have_no_section_for_the_work_loop(self):
        self.assertNotIn("Role Work Loop", composition.SECTION_ORDER)
        self.assertNotIn("Work loop", composition.SECTION_ORDER)
        with self.assertRaises(ValueError):
            composition.assemble_sections("", [("Role Work Loop", "a second copy")])
        self.assertEqual(composition.INSTRUCTION_SECTIONS, frozenset(composition.SECTION_ORDER[:10]))
        # The sections that were rules before are still rules; the identity and what follows are still the context.
        self.assertIn("Engineering workspace and authority", composition.INSTRUCTION_SECTIONS)
        self.assertNotIn("Identity And Assignment", composition.INSTRUCTION_SECTIONS)

    def test_no_skill_named_role_is_managed_or_installed(self):
        self.assertFalse(hasattr(role_workflow, "skill_files"))
        self.assertFalse(hasattr(role_workflow, "SKILL_DIRECTORIES"))
        with tempfile.TemporaryDirectory() as directory:
            for client in (".claude/skills", ".agents/skills"):
                (Path(directory) / client / "role").mkdir(parents=True)
                (Path(directory) / client / "qorqut-cleanup").mkdir(parents=True)
            names = sorted(path.name for path in preparation.managed_skill_directories(Path(directory)))
        self.assertEqual(names, ["qorqut-cleanup", "qorqut-cleanup"])
        self.assertFalse(any(preparation.managed_skill_file(name) for name in preparation.RETIRED_SKILL_FILES))


class LegacySkillVisibility(unittest.TestCase):
    def test_discovery_requires_legacy_capability_and_an_available_operation(self):
        name = "qorqut-role-operations-delegation"
        delegation = {"SKILL.md": f"---\nname: {name}\ndescription: Legacy procedure.\n---\n".encode()}
        role = SimpleNamespace(kind="role", id="ordubashy", version="1.96.0", digest="role",
                               skills=[{"id": "operations-delegation", "name": name}])
        view = SimpleNamespace(consistent=lambda read: read(), skill_files=lambda *args, **kwargs: delegation)
        resolver = SimpleNamespace(require_agentic_view=lambda: view, packages_for_profile=lambda profile: [role],
                                   _extension_skills=lambda *args, **kwargs: ())
        with (mock.patch.object(cleanup_workflow, "skill_metadata", return_value={"name": "cleanup"}),
              mock.patch.object(cleanup_workflow, "skill_files", return_value={"SKILL.md": b"cleanup"})):
            for capabilities, operations, expected in (
                ((), ("delegated_assignments_create",), False),
                (("manage_delegated_assignments",), (), False),
                (("manage_delegated_assignments",), ("delegated_assignments_list",), True),
            ):
                profile = SimpleNamespace(data={"role": {"id": role.id, "version": role.version}},
                                          scope=SimpleNamespace(global_capabilities=capabilities))
                _, files = AgentConfigResolver.managed_skills(resolver, profile, selection={},
                                                               available_operations=operations)
                self.assertEqual(name in files, expected)
                self.assertEqual(sorted(files), sorted(["cleanup", *([name] if expected else [])]))


class WorkspaceFiles(unittest.TestCase):
    def documents(self, ordubashy, *, native_subagents=False, legacy_delegation=False):
        return workspace.documents(Instructions(), display_name="A", agent_id="a", software_boundary="", extension_orientations=(),
                                   ordubashy=ordubashy, code_roots=(), delegate_operations=native_subagents,
                                   inbox_available=False, durable_delegation=legacy_delegation)

    def test_workspace_files_leave_ordubashys_core_rules_to_bootstrap(self):
        files = self.documents(True)
        self.assertNotIn(b"<ordubashy-core>", files["CLAUDE.md"])
        self.assertIn(b"<workspace-claude>", files["CLAUDE.md"])
        self.assertIn(b"<workspace-agents>", files["AGENTS.md"])
        self.assertNotIn(b"<ordubashy-core>", files["AGENTS.md"])

    def test_claude_md_is_its_own_paragraph_and_the_inbox_guidance_and_everything_else_is_in_agents_md(self):
        files = workspace.documents(Instructions(), display_name="A", agent_id="a", software_boundary="Boundary.",
                                    extension_orientations=("<orientation>",), ordubashy=True, code_roots=("/code",),
                                    delegate_operations=False, inbox_available=True, guidance="<guidance>")
        self.assertEqual(files["CLAUDE.md"].split(), [b"<workspace-claude>", b"<workspace-inbox>"])
        agents = files["AGENTS.md"].decode()
        for part in ("<workspace-agents>", "Boundary.", "<orientation>", "<workspace-global-coordination>", "<workspace-identity>",
                     "<workspace-code-roots>", "- `/code`", "<guidance>"):
            self.assertEqual(agents.count(part), 1, part)

    def test_agents_md_holds_the_start_parts_in_order(self):
        files = workspace.documents(Instructions(), display_name="A", agent_id="a", software_boundary="", extension_orientations=(),
                                    ordubashy=False, code_roots=(), delegate_operations=False, inbox_available=False,
                                    rules="RULES", context="CONTEXT", skills="SKILLS", discovery="DISCOVERY", work_loop="WORKLOOP")
        agents = files["AGENTS.md"].decode()
        positions = [agents.index(part) for part in ("<workspace-agents>", "RULES", "CONTEXT", "SKILLS", "DISCOVERY", "WORKLOOP")]
        self.assertEqual(positions, sorted(positions))
        self.assertTrue(agents.endswith("WORKLOOP"), "the work loop is the last thing in the file")
        self.assertNotIn("RULES", files["CLAUDE.md"].decode())

    def test_permanent_workers_and_native_subagents_do_not_require_legacy_delegation(self):
        files = self.documents(True, native_subagents=True)
        self.assertIn(b"<workspace-team-delegation>", files["AGENTS.md"])
        self.assertIn(b"<workspace-native-subagents>", files["AGENTS.md"])
        self.assertNotIn(b"<workspace-team-queue>", files["AGENTS.md"])

    def test_enabled_legacy_delegation_keeps_its_workspace_guidance(self):
        files = self.documents(True, native_subagents=True, legacy_delegation=True)
        self.assertIn(b"<workspace-team-queue>", files["AGENTS.md"])

    def test_a_worker_never_had_them(self):
        files = self.documents(False)
        self.assertNotIn(b"<ordubashy-core>", files["CLAUDE.md"] + files["AGENTS.md"])


if __name__ == "__main__":
    unittest.main()
