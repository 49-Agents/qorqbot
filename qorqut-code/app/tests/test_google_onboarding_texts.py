"""The onboarding texts offer the Google set-up instead of the browser sign-in path, and say who signs in to Google."""
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[3]
DEFAULTS = ROOT / "qorqut-agentic/src/qorqut_agentic/resources/defaults"
MANAGEMENT = DEFAULTS / "operations/agentic-management"
CONNECT_TOOLS = MANAGEMENT / "instructions/onboarding-connect-tools.md"
ABOUT_YOU = MANAGEMENT / "instructions/onboarding-about-you.md"
WORKFLOW = MANAGEMENT / "workflows/get-set-up.yaml"
CALENDAR_DOC = ROOT / "qorqut-code/docs/CALENDAR.md"


def flat(path):
    return " ".join(path.read_text().split())


class ConnectToolsTextTest(unittest.TestCase):
    """PLAN G5: Gmail or Google Calendar goes through the Google set-up; every other service keeps today's path."""

    def test_gmail_and_google_calendar_go_through_the_google_set_up(self):
        text = flat(CONNECT_TOOLS)
        self.assertIn("When the owner's email or calendar is Google (Gmail, Google Calendar), do not use the browser "
                      "path: set up the Google connection instead", text)
        self.assertIn("Run `google_setup` with action `status`", text)
        self.assertIn("`google_setup_start`", text)
        self.assertIn("the owner's one approval", text)

    def test_the_browser_path_stays_for_the_other_services(self):
        text = flat(CONNECT_TOOLS)
        self.assertIn("This website setup opens Shared Chrome from Claude Code or Codex", text)
        self.assertIn("your Browser view", text)
        self.assertIn("password or code", text)   # still the fallback, and only that
        self.assertIn("`extensions_setup` with `start` for `whatsapp`", text)   # was `whatsapp_setup`, which is gone

    def test_it_says_the_owner_signs_in_to_google_and_never_gives_a_password(self):
        text = flat(CONNECT_TOOLS)
        self.assertIn("**Google** (Gmail, Google Calendar): run the Google set-up above", text)
        self.assertIn("signs in to Google themselves in the live browser view", text)
        self.assertIn("never ask for or type their Google password", text)


class AboutYouTextTest(unittest.TestCase):
    def test_the_tools_question_names_google(self):
        text = flat(ABOUT_YOU)
        self.assertIn("Gmail and Google Calendar are set up by me in a later step", text)
        for choice in ("`email`", "`calendar`", "`chat`", "`documents`"):
            self.assertIn(choice, text)


class WorkflowTextTest(unittest.TestCase):
    def test_the_connect_tools_step_reaches_the_text_that_names_google_setup(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        step = next(item for item in workflow["steps"] if item["id"] == "connect-tools")
        self.assertEqual(step["instruction_ref"], "agentic-management/onboarding-connect-tools")
        _, _, name = step["instruction_ref"].partition("/")
        path = MANAGEMENT / "instructions" / (name + ".md")
        self.assertTrue(path.exists(), path)
        self.assertIn("`google_setup`", path.read_text())


class CalendarDocTest(unittest.TestCase):
    """The doc that says how Google Calendar is connected: Ordubashy does it now, not a helper the reader runs by hand."""

    def test_it_describes_the_google_connection(self):
        text = flat(CALENDAR_DOC)
        self.assertIn("which the owner's Ordubashy sets up with `google_setup`", text)
        self.assertIn("Settings > Connections > Google", text)
        self.assertNotIn("python -m qorqut_google_calendar.connect", text)


if __name__ == "__main__":
    unittest.main()
