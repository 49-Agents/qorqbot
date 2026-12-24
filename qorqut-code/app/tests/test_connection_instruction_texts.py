"""The texts that tell Ordubashy and the owner how to connect OpenRouter, WhatsApp, Slack and Google name the tools and
steps the converted extensions really have, and none still names a tool that no longer exists."""
from pathlib import Path
import re
import unittest

from qorqut.bootstrap import qorqbot_guide

ROOT = Path(__file__).resolve().parents[3]
DEFAULTS = ROOT / "qorqut-agentic/src/qorqut_agentic/resources/defaults/operations"
MANAGEMENT = DEFAULTS / "agentic-management"
ONBOARDING_OPENROUTER = MANAGEMENT / "instructions/onboarding-openrouter.md"
CONNECT_TOOLS = MANAGEMENT / "instructions/onboarding-connect-tools.md"
VOICE_INPUT = MANAGEMENT / "skills/set-up-voice-input/SKILL.md"
SET_UP_GOOGLE = MANAGEMENT / "skills/set-up-google/SKILL.md"
SET_UP_SLACK = MANAGEMENT / "skills/set-up-slack/SKILL.md"
OWNER_SETTINGS = DEFAULTS / "imported-role-skills/native/skills/owner-settings/SKILL.md"
WHATSAPP_GUIDANCE = DEFAULTS / "source-instructions/whatsapp/qorqut_whatsapp/guidance.md"
GONE = ("whatsapp_setup", "slack_setup")
OLD_GMAIL = re.compile(r"(?<![a-z_])gmail_")


def flat(path):
    return " ".join(path.read_text().split())


class OpenRouterTextsTest(unittest.TestCase):
    """The tool `openrouter_status` reaches Ordubashy only once OpenRouter is set up, so neither text may decide by it."""

    def test_they_decide_by_the_entry_in_the_extension_list(self):
        for path in (ONBOARDING_OPENROUTER, VOICE_INPUT):
            with self.subTest(path.name):
                text = flat(path)
                self.assertIn("`extensions_list`", text)
                self.assertIn("`not_set_up`", text)
                self.assertNotIn("If the tool is not offered", text)

    def test_they_set_it_up_with_the_key_and_leave_signing_in_to_the_owner(self):
        for path in (ONBOARDING_OPENROUTER, VOICE_INPUT):
            with self.subTest(path.name):
                text = flat(path)
                self.assertIn("`extensions_setup`", text)
                self.assertIn("`give`", text)
                self.assertIn("`settings_set`", text)
                self.assertIn("`extension_key`", text)
        text = flat(VOICE_INPUT)
        self.assertIn("**Sign in**", text)
        self.assertIn("**Paste a key**", text)
        self.assertNotIn("Press Connect", text)
        self.assertNotIn("Connect.", text)

    def test_the_onboarding_step_covers_each_status_and_keeps_the_status_check(self):
        text = flat(ONBOARDING_OPENROUTER)
        for status in ("`not_set_up`", "`setting_up`", "`needs_attention`", "`ready`", "`key_refused`"):
            self.assertIn(status, text)
        self.assertIn("`openrouter_status`", text)
        self.assertIn("the saved OpenRouter key no longer works", text)

    def test_the_voice_input_skill_keeps_its_status_check_for_a_connected_key(self):
        text = flat(VOICE_INPUT)
        self.assertIn("`openrouter_status`", text)
        self.assertIn("`key_refused`", text)

    def test_owner_settings_leaves_only_the_sign_in_of_the_two_clients_to_ordubashy(self):
        text = flat(OWNER_SETTINGS)
        self.assertNotIn("Claude Code, Codex or OpenRouter happens", text)
        self.assertIn("Signing in to Claude Code or Codex happens on that service's own page: you start it, the owner "
                      "finishes it", text)
        self.assertIn("Signing in to OpenRouter is the owner's, on the OpenRouter card", text)


class ConnectToolsTextTest(unittest.TestCase):
    def test_whatsapp_is_linked_with_extensions_setup_and_the_code_is_scanned_on_its_card(self):
        text = flat(CONNECT_TOOLS)
        self.assertIn("**WhatsApp**: run `extensions_setup` with `start` for `whatsapp`", text)
        self.assertIn("on the WhatsApp card (Settings, Connections)", text)
        self.assertIn("Settings, Linked devices, Link a device", text)
        self.assertIn("never shown in Chat", text)

    def test_slack_hands_in_its_two_tokens_with_extensions_setup(self):
        text = flat(CONNECT_TOOLS)
        self.assertIn("`app_token`", text)
        self.assertIn("`user_token`", text)
        self.assertIn("`extensions_setup` `give`", text)

    def test_no_old_tool_is_named(self):
        text = CONNECT_TOOLS.read_text()
        for name in GONE:
            self.assertNotIn(name, text)


class GoogleSkillTextTest(unittest.TestCase):
    def test_the_gmail_tools_carry_the_google_prefix(self):
        text = flat(SET_UP_GOOGLE)
        self.assertIn("`google_gmail_*`", text)
        for name in ("`google_gmail_send`", "`google_gmail_reply`", "`google_gmail_forward`"):
            self.assertIn(name, text)
        self.assertIsNone(OLD_GMAIL.search(text))


class SlackSkillTextTest(unittest.TestCase):
    def test_it_connects_with_extensions_setup_and_names_no_tool_that_is_gone(self):
        text = flat(SET_UP_SLACK)
        self.assertIn("`extensions_setup`", text)
        self.assertIn("`app_token`", text)
        self.assertIn("`user_token`", text)
        self.assertIn("`give`", text)
        for name in GONE:
            self.assertNotIn(name, text)

    def test_disconnecting_is_the_owners_on_the_slack_card(self):
        text = flat(SET_UP_SLACK)
        self.assertIn("Disconnecting is the owner's, on the Slack card in Settings, Connections", text)
        self.assertNotIn("action `disconnect`", text)


class GuideTextTest(unittest.TestCase):
    def test_the_openrouter_card_has_sign_in_and_paste_a_key_and_no_connect_button(self):
        text = " ".join(qorqbot_guide.SKILL.split())
        self.assertIn("The owner presses **Sign in** on the OpenRouter card and signs in or creates an account on "
                      "OpenRouter's own page, or presses **Paste a key**", text)
        self.assertNotIn("presses **Connect** on the OpenRouter card", text)

    def test_whatsapp_and_slack_are_set_up_with_extensions_setup(self):
        text = " ".join(qorqbot_guide.SKILL.split())
        self.assertIn("`extensions_setup` (`start`, then `status`)", text)
        self.assertIn("hands in the two tokens with `extensions_setup` (`give`)", text)
        for name in GONE:
            self.assertNotIn(name, text)

    def test_google_is_still_set_up_with_google_setup(self):
        text = " ".join(qorqbot_guide.SKILL.split())
        self.assertIn("`google_setup` (`status`, then the owner's one approval with `google_setup_start`)", text)


class WhatsappGuidanceTextTest(unittest.TestCase):
    def test_linking_the_phone_starts_with_extensions_setup(self):
        text = flat(WHATSAPP_GUIDANCE)
        self.assertIn("Linking the phone starts with `extensions_setup` (action `start`, extension `whatsapp`)", text)
        self.assertIn("the owner scans the code on the WhatsApp card in Settings > Connections, never in Chat", text)
        self.assertNotIn("whatsapp_setup", text)


class NoOldNamesTest(unittest.TestCase):
    def test_no_instruction_text_of_the_agentic_layer_names_a_tool_that_is_gone(self):
        for path in sorted(DEFAULTS.rglob("*.md")):
            text = path.read_text()
            with self.subTest(str(path.relative_to(DEFAULTS))):
                for name in GONE:
                    self.assertNotIn(name, text)
                self.assertIsNone(OLD_GMAIL.search(text))


if __name__ == "__main__":
    unittest.main()
