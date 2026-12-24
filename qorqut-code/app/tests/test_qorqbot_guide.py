from pathlib import Path
import shutil
import tempfile
import unittest

import yaml

from qorqut.bootstrap import qorqbot_guide
from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS
from qorqut.bootstrap.preparation import managed_skill_file


class QorqbotGuideTest(unittest.TestCase):
    def test_written_for_both_clients_under_its_own_name(self):
        files = qorqbot_guide.skill_files()
        self.assertEqual(set(files), {".claude/skills/qorqut-qorqbot-guide/SKILL.md", ".agents/skills/qorqut-qorqbot-guide/SKILL.md"})
        front = yaml.safe_load(files[".claude/skills/qorqut-qorqbot-guide/SKILL.md"].decode().split("---", 2)[1])
        self.assertEqual(front["name"], qorqbot_guide.SKILL_NAME)
        self.assertTrue(front["description"])
        self.assertTrue(all(managed_skill_file(name) for name in files))

    def test_ordubashy_can_open_it_on_demand(self):
        self.assertNotIn(qorqbot_guide.SKILL_NAME, ALWAYS_SKILLS)

    def test_it_never_tells_the_owner_to_use_role_commands(self):
        text = qorqbot_guide.SKILL
        self.assertIn("Never tell the owner to open a terminal window on their computer or `cd` into an agent folder.", text)
        self.assertNotIn("/role", text)
        self.assertNotIn("$role", text)
        self.assertIn("With managed sessions the owner types no command at all", text)
        self.assertIn("with Terminals the only command is `claude`, typed in\nthe agent's own Terminal in the dashboard", text)
        self.assertNotIn("qorqut-role-qorqbot-guide", text)

    def test_it_describes_both_ways_agents_run_and_no_terminal_start_by_the_owner(self):
        text = qorqbot_guide.SKILL
        for phrase in ("Qorqbot downloads Claude Code and Codex itself", "**Settings > Model/Provider**", "closes after 15 idle minutes",
                       "**End session**", "stays off until the owner", "**How agents run**", "**Managed sessions (recommended)**",
                       "**Terminals (legacy)**", "the default", "under the current settings permissions", "tmux",
                       "Claude Code roster",
                       "conversations carry over", "the dashboard shows which mode applies", "nothing starts it by itself",
                       "until the owner opens that Terminal and runs `claude` there"):
            self.assertIn(phrase, text)
        for gone in (">_", "Trusted agent folders", "trust this folder", "Chat has no Start button.\n- To start Ordubashy",
                     "Qorqbot starts every agent itself", "starts and runs itself", "agent_terminal_status"):
            self.assertNotIn(gone, text)

    def test_it_matches_the_dashboard_and_default_project_policy(self):
        flat = " ".join(qorqbot_guide.SKILL.split())
        for current in ("**Model/Provider**", "Choose **Day** or **Week**", "appear in **Testing mode**",
                        "Follow any Signoff the policy requires",
                        "company name for work", "product-email preference"):
            self.assertIn(current, flat)
        for stale in ("**Todo**", "3-day", "**Add event**", "**My calendars**", "asks for a Signoff before anything is created"):
            self.assertNotIn(stale, flat)

    def test_it_says_google_is_connected_by_ordubashy_and_not_from_settings(self):
        flat = " ".join(qorqbot_guide.SKILL.split())
        self.assertIn("each with its status: OpenRouter, treg, WhatsApp, Google and Slack", flat)
        self.assertIn("**Google** connects the owner's Gmail and Google Calendar to Qorqbot", flat)
        self.assertIn("`google_setup` (`status`, then the owner's one approval with `google_setup_start`)", flat)
        self.assertIn("no Connect button, because set-up is Ordubashy's job", flat)
        self.assertIn("ask Ordubashy to set it up: he asks the owner once for approval", flat)
        # Drive is not part of the Google connection yet: it stays on the browser path.
        self.assertIn("Google Drive and Notion are used through the agent browser", flat)
        for stale in ("It cannot be connected from Settings",
                      "`qorqbot calendar-connect` with the owner's own Google Cloud OAuth desktop client",
                      "It shows events only once Google Calendar is connected"):
            self.assertNotIn(stale, flat)


class GuideProjectionTest(unittest.TestCase):
    """The guide sits beside managed skills without being one, and must not read as drift or a manual addition."""

    def setUp(self):
        self.workspace = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.workspace)
        from qorqut.bootstrap.preparation import content_hash
        self.files = {}
        for name, body in qorqbot_guide.skill_files().items():
            path = self.workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            self.files[name] = content_hash(body)

    def drift(self):
        from qorqut.bootstrap.preparation import inspect_projection
        projection = {"files": self.files, "selected_skills": {}}
        return inspect_projection(self.workspace, projection, runtime="claude-code") + \
            inspect_projection(self.workspace, projection, runtime="codex")

    def test_the_generated_guide_is_not_drift(self):
        self.assertEqual(self.drift(), [])

    def test_a_changed_or_extra_file_in_it_still_is(self):
        (self.workspace / ".claude/skills/qorqut-qorqbot-guide/notes.md").write_text("added by hand")
        (self.workspace / ".agents/skills/qorqut-qorqbot-guide/SKILL.md").write_text("edited")
        self.assertEqual(sorted(self.drift()), [".agents/skills/qorqut-qorqbot-guide/SKILL.md",
                                                ".claude/skills/qorqut-qorqbot-guide/notes.md"])

    def test_other_unselected_managed_names_are_still_drift(self):
        stray = self.workspace / ".claude/skills/qorqut-something-else"
        stray.mkdir(parents=True)
        self.assertIn(".claude/skills/qorqut-something-else", self.drift())


if __name__ == "__main__":
    unittest.main()
