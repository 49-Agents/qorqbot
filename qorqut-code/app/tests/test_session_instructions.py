"""The shipped session role and Ordubashy's session-management instructions."""

from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from uuid import uuid4

import yaml

from qorqut.agents.context import ContextSource, compose_context
from qorqut.agents.models import AgentProfile
from qorqut_agentic.behavior import sources as instruction_sources
from qorqut_agentic.behavior.instructions import render_skill_discovery, render_skills, skill_gate_covers, skill_gate_tools
from qorqut_agentic.behavior.seeds import runtime_defaults


ROOT = (Path(__file__).resolve().parents[3]
        / "qorqut-agentic/src/qorqut_agentic/resources/defaults")
ROLES = "roles/imported-roles/native/roles"


def role(name):
    return yaml.safe_load((ROOT / ROLES / name / "role.yaml").read_text(encoding="utf-8"))
SKILL = ROOT / "operations/imported-role-skills/native/skills/session-management/SKILL.md"


class SessionPackageTest(unittest.TestCase):
    def test_session_policy_excludes_signoffs_todo_reminders_attention_and_task_completion(self):
        # No cards, no Todo, no reminders (no `schedules_message_*` tool), no attention, no Task completion; the one added
        # tool is session_report. A session never receives a reminder or any scheduled message.
        session = role("session")
        policy = session["default_tool_policy"]
        self.assertEqual(policy.get("session_report"), "allow")
        self.assertEqual(policy.get("browser_turn"), "allow")
        self.assertFalse(any(name.startswith(("signoffs_", "todo_", "reminders_", "schedules_message_", "attention_"))
                             or name == "tasks_complete" for name in policy))
        self.assertEqual((session["id"], session["version"]), ("session", "1.0.7"))
        self.assertNotIn("reminders", {skill["id"] for skill in session["skills"]})
        for skill in session["skills"]:
            self.assertTrue((ROOT / skill["path"]).is_file(), skill["path"])
        brief = (ROOT / session["brief"]).read_text(encoding="utf-8")
        for part in ("BRIEF.md", "project `work/`", "comments on the linked Tasks", "session_report",
                     "Ordubashy owns the Tasks", "cannot contact the owner",
                     "important or irreversible step", "Work only in tabs you opened"):
            self.assertIn(part, brief)
        self.assertNotIn("todo", brief.lower())
        self.assertNotIn("inbox", brief.lower())

    def test_ordubashy_package_contains_the_management_skill(self):
        ordubashy = role("ordubashy")
        self.assertEqual(ordubashy["version"], "1.141.0")
        self.assertEqual(role("learning-applier")["version"], "1.51.0")
        self.assertEqual(ordubashy["default_tool_policy"]["preference_set"], "signoff")
        self.assertIn("session-management", {skill["id"] for skill in ordubashy["skills"]})
        text = SKILL.read_text(encoding="utf-8")
        metadata = yaml.safe_load(text.split("---", 2)[1])
        gated = skill_gate_tools(metadata["read_for"])
        for operation in ("sessions_start", "sessions_wait", "sessions_send", "sessions_stop", "sessions_list", "sessions_get"):
            self.assertTrue(any(skill_gate_covers(pattern, operation) for pattern in gated), operation)
        self.assertFalse(any(skill_gate_covers(pattern, "session_report") for pattern in gated))
        for part in ("a Task, your own text or a saved workflow", "Keep linked Tasks with you",
                     "Gather the evidence", "Write the brief", "with no Signoff", "needs no Signoff",
                     "do not make a card for the", "`crashed`", "to-read Signoff", "no automatic restart",
                     "browser tab", "close those Tasks", "browser-helper", "single quick page reads"):
            self.assertIn(part, text)
        for removed in ("brief_submit", "owner-brief"):
            self.assertNotIn(removed, text)
        runtime = runtime_defaults()
        for provider, folder in (("codex", ".agents"), ("claude-code", ".claude")):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                workspace = Path(directory).resolve()  # the temporary folder is behind a symbolic link on macOS
                installed = workspace / folder / "skills/qorqut-role-session-management/SKILL.md"
                installed.parent.mkdir(parents=True)
                installed.write_text(text, encoding="utf-8")
                discovery = render_skill_discovery(runtime, workspace, provider)
                rendered = render_skills(runtime, workspace, provider, names=("qorqut-role-session-management",))
                self.assertIn("session-management", discovery)
                self.assertNotIn("owner-brief", discovery)
                self.assertIn("Gather the evidence", rendered)
                self.assertIn("Write the brief", rendered)
                self.assertNotIn("brief_submit", rendered)
                self.assertNotIn("owner-brief", rendered)

    def test_browser_work_uses_a_type_that_does_not_ship_only_when_it_is_listed(self):
        from qorqut.sessions import types
        self.assertEqual(types.BUILTIN["id"], "general")  # the only type of a new installation
        work = " ".join(SKILL.read_text(encoding="utf-8").split("## Browser work", 1)[1].split())
        self.assertIn("of type `browser-helper` when `sessions_types_list` shows it and `general` otherwise", work)

    def test_ordubashy_guidance_uses_sessions_after_retirement(self):
        messages = ROOT / "operations/runtime-instructions/messages"
        paths = [messages / (name + ".md") for name in
                 ("ordubashy-core", "attention-oversight", "initial-ordubashy-assignment")]
        paths.append(SKILL)
        for path in paths:
            text = path.read_text(encoding="utf-8").lower()
            for obsolete in ("permanent worker", "tasks_delegate", "tasks_step_", "attention_workflow_update", "delegation",
                             "agent_terminal_", "viewbox", "agents_create", "brief_submit", "owner-brief"):
                self.assertNotIn(obsolete, text, path)
        core = paths[0].read_text(encoding="utf-8")
        for instruction in ("Own all Tasks", "start the session with `sessions_start`", "task_ids",
                            "session_report", "checks the result and closes the Task",
                            "sessions_send", "sessions_wait", "sessions_stop",
                            "When a session starts work on a Task, use the Task's `status_line` to say what work has started."):
            self.assertIn(instruction, core)

    def test_the_core_working_rules_are_instructions_and_context_starts_with_the_identity(self):
        from qorqut_agentic.behavior.composition import INSTRUCTION_SECTIONS, SECTION_ORDER
        self.assertIn("Working Rules", INSTRUCTION_SECTIONS)
        self.assertEqual([title for title in SECTION_ORDER if title not in INSTRUCTION_SECTIONS][0], "Identity And Assignment")


def shipped(path):
    return instruction_sources.seed_bytes("host", "app/qorqut/agentic/assets/" + path + ".md").decode()


def composed(role_id):
    """The mandatory context of an agent of this role, over the shipped instruction texts."""
    view = SimpleNamespace(
        resource=lambda source, path, symbol=None: {"encoding": "utf-8",
                                                    "content": instruction_sources.seed_bytes(source, path).decode()},
        runtime_instructions=runtime_defaults,
        role_brief=lambda role: {"body": "Role brief.", "revision": 1, "sha256": "sha256:brief", "path": "BRIEF.md"})
    profile = AgentProfile({"agent_id": str(uuid4()), "profile_revision": 1, "name": "agent", "display_name": "Agent",
                            "role": {"id": role_id}, "scope": {"kind": "ecosystem", "global_capabilities": []},
                            "assignment_brief": "Do the work.", "plugins": []})
    sources = {key: ContextSource(key, f"Text of {key}.", 1, "sha256:" + key, key, "core")
               for key in ("foundation", "user-preferences/preferences", "ecosystem", "ecosystem-agent")}
    return compose_context(
        profile, SimpleNamespace(id=role_id, version="1.0.0", manifest={"scope_brief": "ecosystem-agent"}), sources,
        effective_config_id="c", workspace="/session", project=None, agentic_view=view,
        available_operations=frozenset({"session_report", "tasks_list", "tasks_update", "tasks_comment"}))["rendered"]


class SessionReportTextTest(unittest.TestCase):
    OWNER_FACING = ("completion-report", "thread-replies", "capability-handoffs")

    def test_a_session_is_told_one_way_to_ask_and_the_others_keep_their_texts(self):
        session, other = composed("session"), composed("learning-applier")
        for name in self.OWNER_FACING:
            self.assertNotIn(shipped(name).strip(), session, name)
            self.assertIn(shipped(name).strip(), other, name)
        for name in ("owner-decisions", "trusted-handoffs"):
            self.assertIn(shipped(name).strip(), session, name)
            self.assertIn(shipped(name).strip(), other, name)
        self.assertEqual(session.count(shipped("session-report")), 1)
        self.assertNotIn(shipped("session-report"), other)
        for rule in ("Do not create an owner Task or a Signoff and do not contact the owner",
                     "no approval", "required approvals", "not an instruction to run it",
                     "never write a credential", "only when the requested outcome is verified"):
            self.assertIn(rule, shipped("session-report"))


if __name__ == "__main__":
    unittest.main()
