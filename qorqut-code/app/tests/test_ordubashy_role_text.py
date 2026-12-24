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
from qorqut_agentic.behavior import composition, instructions as instruction_policy, workspace
from qorqut_agentic.behavior.seeds import runtime_defaults

SOURCE = "app/qorqut/agentic/assets/role-workflow.md"
TEXT = text.bundled("host", SOURCE)


class Instructions:
    def render(self, name, **values):
        return f"<{name}>\n"


def paragraphs(text):
    return re.split(r"\n{2,}", text)


class RoleTextForOrdubashy(unittest.TestCase):
    def test_oversight_and_roles_preserve_owner_selection_and_local_edits(self):
        root = Path(__file__).resolve().parents[3] / "qorqut-agentic/src/qorqut_agentic/resources/defaults"
        messages = root / "operations/runtime-instructions/messages"
        def message(name):
            return (messages / (name + ".md")).read_text(encoding="utf-8")
        core = message("ordubashy-core")
        self.assertNotIn("writing_style", core)
        self.assertIn("preference_set", core)
        self.assertIn("preferences_list", core)
        self.assertIn("owner approves the diff", core)
        self.assertNotIn("owner_directive_capture", core)
        application = (root / "overseer/overseer-role-skills/native/skills/learning-application/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("instruction_behavior", application)
        self.assertIn("instruction_control", application)
        email = root / "operations/source-instructions/email/skills/email-management"
        for file in ("SKILL.md", "instance-template/SKILL.md", "instance-template/instructions.md"):
            guidance = (email / file).read_text(encoding="utf-8")
            self.assertIn("preference_set", guidance)
            self.assertNotIn("owner_directive_capture", guidance)
            self.assertNotIn("as a flare", guidance.lower())
        review = (root / "overseer/overseer/instructions/record-direct-instruction.md").read_text(encoding="utf-8")
        self.assertIn("agentic_delta_proposal_get", review)
        self.assertIn("Needs your input is derived", message("attention-oversight"))
        team_delegation = message("workspace-team-delegation")
        self.assertNotIn("Assign to <worker>", team_delegation)
        self.assertIn("sessions_start(task_ids)", team_delegation)
        for name in ("initial-ordubashy-assignment", "attention-board", "attention-oversight"):
            for old in ("delegate independent execution", "create more agents", "delegate useful work",
                        "set its status to waiting or blocked"):
                self.assertNotIn(old, message(name).lower())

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

    def test_ordubashy_marks_tasks_working_with_tasks_update(self):
        self.assertIn("marks it working with tasks_update", " ".join(TEXT.split()))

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


class DelegationRules(unittest.TestCase):
    def test_parallel_reads_keep_existing_assignments_and_production_briefs(self):
        resources = Path(__file__).resolve().parents[3] / "qorqut-agentic/src/qorqut_agentic/resources/defaults"
        messages = resources / "operations/runtime-instructions/messages"
        core = " ".join((messages / "ordubashy-core.md").read_text(encoding="utf8").split())
        self.assertIn("Use sessions for new searches, comparisons and evidence gathering", core)
        self.assertIn("Run independent questions in parallel", core)
        self.assertNotIn("tasks_delegate", core)
        self.assertNotIn("tasks_step_", core)
        self.assertIn("start the session with `sessions_start`. Include `task_ids` for linked Tasks.", core)
        self.assertIn("session_report", core)
        self.assertIn("checks the result and closes the Task", core)
        self.assertIn("Start a session for the authorized work as in step 4.", core)
        self.assertIn("For a substantive deliverable, find or create the Task as in step 1 and stay its Worker.", core)
        self.assertIn("PDFs, IP documents, specifications, websites, code", core)
        self.assertIn("When a session starts work on a Task, use the Task's `status_line` to say what work has started.", core)
        self.assertIn("When the owner asks for a brief or handoff, establish what they want delivered.", core)
        for removed in ("brief_submit", "owner-brief", "submit the existing owner brief",
                        "Delivered:", "Returned:", "Not doing:", "Assign:"):
            self.assertNotIn(removed, core)
        self.assertNotIn("brief is pending", (messages / "attention-oversight.md").read_text(encoding="utf8"))
        for name in ("attention-board", "attention-oversight", "operational-intake",
                     "initial-ordubashy-assignment", "workspace-team-delegation", "ordubashy-core"):
            reminder = (messages / (name + ".md")).read_text(encoding="utf8")
            self.assertNotRegex(reminder.lower(), "delegate independent execution|delegate useful work|create more (agents|workers)|give no worker new work")
        self.assertNotIn("He gives no worker new work", TEXT)


class OneCopy(unittest.TestCase):
    def test_the_managed_rules_have_no_section_for_the_work_loop(self):
        self.assertNotIn("Role Work Loop", composition.SECTION_ORDER)
        self.assertNotIn("Work loop", composition.SECTION_ORDER)
        with self.assertRaises(ValueError):
            composition.assemble_sections("", [("Role Work Loop", "a second copy")])
        self.assertEqual(composition.INSTRUCTION_SECTIONS, frozenset(composition.SECTION_ORDER[:11]))
        # The sections that were rules before are still rules; the identity and what follows are still the context.
        self.assertIn("Engineering workspace and authority", composition.INSTRUCTION_SECTIONS)
        self.assertNotIn("Identity And Assignment", composition.INSTRUCTION_SECTIONS)

    def test_session_management_skill_and_ordubashy_rules_render_through_the_production_paths(self):
        defaults = Path(__file__).resolve().parents[3] / "qorqut-agentic/src/qorqut_agentic/resources/defaults"
        source = defaults / "operations/imported-role-skills/native/skills/session-management/SKILL.md"
        role = (defaults / "roles/imported-roles/native/roles/ordubashy/role.yaml").read_text(encoding="utf-8")
        self.assertIn("id: session-management", role)
        runtime = runtime_defaults()
        for provider, folder in (("codex", ".agents"), ("claude-code", ".claude")):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                directory = str(Path(directory).resolve())
                skill = Path(directory) / folder / "skills/qorqut-role-session-management/SKILL.md"
                skill.parent.mkdir(parents=True)
                skill.write_bytes(source.read_bytes())
                discovery = instruction_policy.render_skill_discovery(runtime, directory, provider)
                rendered = instruction_policy.render_skills(runtime, directory, provider,
                                                            names=("qorqut-role-session-management",))
                self.assertIn("session-management", discovery)
                self.assertNotIn("owner-brief", discovery)
                self.assertIn('<skill name="qorqut-role-session-management"', rendered)
                normalized = " ".join(rendered.split())
                for guidance in ("Keep linked Tasks with you", "Gather the evidence", "Write the brief",
                                 "tasks_get", "tasks_thread_get", "context_find", "context_search",
                                 "refresh_cursor", "next_cursor", "incomplete_reasons",
                                 "Do not invent a specification, acceptance criteria or an execution plan.",
                                 "Quote only text you inspected and keep it verbatim.",
                                 "Never change sharing to make a link work.",
                                 "Exclude credentials and unrelated private information.",
                                 "Explain any missing evidence",
                                 "Say what work is authorized, what result is expected and when to stop.",
                                 "project's `work/` folder",
                                 "Send it with the start. Do not send a second assignment message."):
                    self.assertIn(guidance, normalized)
                for removed in ("brief_submit", "owner-brief"):
                    self.assertNotIn(removed, rendered)
        core = runtime.render("ordubashy-core")
        self.assertIn("When the owner asks for a brief or handoff", core)
        self.assertIn("status_line", core)
        for removed in ("brief_submit", "owner-brief"):
            self.assertNotIn(removed, core)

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


class RetiredSkillVisibility(unittest.TestCase):
    def test_a_role_version_that_still_lists_the_delegation_skill_gets_no_text_for_it(self):
        name = "qorqut-role-operations-delegation"
        delegation = {"SKILL.md": f"---\nname: {name}\ndescription: Legacy procedure.\n---\n".encode()}
        role = SimpleNamespace(kind="role", id="ordubashy", version="1.109.0", digest="role",
                               skills=[{"id": "operations-delegation", "name": name}])
        view = SimpleNamespace(consistent=lambda read: read(), _bindings={},
                               layer=SimpleNamespace(catalog=SimpleNamespace(read_entry=lambda ref: {"resources": []})),
                               skill_files=lambda *args, **kwargs: delegation)
        resolver = SimpleNamespace(require_agentic_view=lambda: view, packages_for_profile=lambda profile: [role],
                                   _extension_skills=lambda *args, **kwargs: ())
        with (mock.patch.object(cleanup_workflow, "skill_metadata", return_value={"name": "cleanup"}),
              mock.patch.object(cleanup_workflow, "skill_files", return_value={"SKILL.md": b"cleanup"})):
            for capabilities in ((), ("manage_delegated_assignments",)):
                profile = SimpleNamespace(data={"role": {"id": role.id, "version": role.version}},
                                          scope=SimpleNamespace(global_capabilities=capabilities))
                _, files = AgentConfigResolver.managed_skills(resolver, profile, selection={},
                                                               available_operations=("delegated_assignments_list",))
                self.assertEqual(sorted(files), ["cleanup"])


class WorkspaceFiles(unittest.TestCase):
    def test_software_policy_appears_once_when_already_in_orientation(self):
        files = workspace.documents(Instructions(), display_name="A", agent_id="a", software_boundary="Boundary.\n",
                                    extension_orientations=(), ordubashy=True, code_roots=(), delegate_operations=False,
                                    inbox_available=False, rules="## Work Orientation\n\nBoundary.\n")
        self.assertEqual(files["AGENTS.md"].count(b"Boundary."), 1)

    def documents(self, ordubashy, *, native_subagents=False):
        return workspace.documents(Instructions(), display_name="A", agent_id="a", software_boundary="", extension_orientations=(),
                                   ordubashy=ordubashy, code_roots=(), delegate_operations=native_subagents,
                                   inbox_available=False)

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
                                    rules="RULES", context="CONTEXT", skills="SKILLS", work_loop="WORKLOOP")
        agents = files["AGENTS.md"].decode()
        positions = [agents.index(part) for part in ("<workspace-agents>", "RULES", "CONTEXT", "SKILLS", "WORKLOOP")]
        self.assertEqual(positions, sorted(positions))
        self.assertTrue(agents.endswith("WORKLOOP"), "the work loop is the last thing in the file")
        self.assertNotIn("RULES", files["CLAUDE.md"].decode())

    def test_permanent_workers_and_native_subagents_need_no_legacy_delegation(self):
        files = self.documents(True, native_subagents=True)
        self.assertIn(b"<workspace-team-delegation>", files["AGENTS.md"])
        self.assertIn(b"<workspace-native-subagents>", files["AGENTS.md"])
        self.assertNotIn(b"<workspace-team-queue>", files["AGENTS.md"])

    def test_a_worker_never_had_them(self):
        files = self.documents(False)
        self.assertNotIn(b"<ordubashy-core>", files["CLAUDE.md"] + files["AGENTS.md"])


if __name__ == "__main__":
    unittest.main()
