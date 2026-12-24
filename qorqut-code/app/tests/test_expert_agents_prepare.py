"""Prepare an expert session's work folder (``expert_agents/prepare.py``).

Nothing here starts a client: only the files the session's client reads are written, and the checks are about what they hold.
"""

import json
import os
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from qorqut.bootstrap.owner_rules import preferences_hash
from qorqut.expert_agents import prepare
from qorqut.expert_agents.access import GroupSkills

SESSION = "abc234"
ENDPOINT = "http://127.0.0.1:1096"
INSTRUCTIONS = ("# Who you are\n\nYour work folder is {work folder}.\n\n"
                "{missing tools note, only when the class names tools this installation does not have}\n")
MESSAGE_HOOK = ("Before you answer: update the summary.\n"
                "{only while the session has no name: Also give this session a short name in SESSION.md.}\n")


def class_def(*, instructions=INSTRUCTIONS, message_hook=MESSAGE_HOOK, web="full"):
    return SimpleNamespace(instructions=instructions, message_hook=message_hook,
                           tools=SimpleNamespace(web=web, operational="read", context="read",
                                                groups=(), add=(), remove=()))


class Prepared(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="expert-prepare-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        self.work = self.base / "operations/expert-agents/work/business-planner" / SESSION
        self.work.mkdir(parents=True, mode=0o700)

    def prepare(self, class_object=None, *, credential="token-1", missing=(), startup="", extension_skills=None):
        return prepare.prepare(self.work, class_object or class_def(), endpoint=ENDPOINT, session_id=SESSION,
                               instance_root=self.base, credential=credential, missing=missing, startup=startup,
                               extension_skills=extension_skills)

    def test_the_general_preferences_are_one_section_that_a_failed_read_keeps(self):
        given = GroupSkills()
        given.preferences = "Use short lists.\n"
        self.prepare(startup="# Startup context\n\nEvidence.", extension_skills=given)
        section = "\n# Preferences\n[source=user-preferences/preferences; hash=%s]\nUse short lists.\n" % (
            preferences_hash(given.preferences))
        first = (self.work / "AGENTS.md").read_text()
        self.assertEqual(first.count("Use short lists."), 1)
        self.assertLess(first.index(section), first.index("# Startup context"))
        for unread in (prepare.UNREAD, GroupSkills()):    # the skills, or only the preferences, could not be read
            self.prepare(extension_skills=unread)
            self.assertIn(section, (self.work / "AGENTS.md").read_text())
            self.assertEqual((self.work / prepare.PREFERENCES_FILE).read_text(), given.preferences)
            snapshot = json.loads((self.work / prepare.RULES_SNAPSHOT).read_text())
            self.assertEqual(snapshot["preferences"], preferences_hash(given.preferences))

    def test_every_client_file_is_written(self):
        written = self.prepare()
        self.assertEqual(sorted(written), sorted([
            "AGENTS.md", "CLAUDE.md", ".mcp.json", ".claude/settings.local.json", ".codex/config.toml",
            ".codex/hooks.json", ".expert/credential", ".expert/launch-settings.json", ".expert/owner-rules.json"]))
        for name in written:
            self.assertTrue((self.work / name).is_file(), name)
        self.assertEqual((self.work / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertEqual((self.work / ".expert/credential").read_text(), "token-1")
        self.assertEqual(os.stat(self.work / ".expert/credential").st_mode & 0o777, 0o600)
        # The server entry is the client's authorization now, so the old header helper is gone.
        self.assertFalse((self.work / ".expert/headers").exists())
        self.assertEqual(os.stat(self.work / ".mcp.json").st_mode & 0o777, 0o600)

    def test_both_mcp_entries_carry_the_issued_bearer_as_a_fixed_header(self):
        self.prepare()
        claude = json.loads((self.work / ".mcp.json").read_text())["mcpServers"]["qorqbot"]
        self.assertEqual(claude["type"], "http")
        self.assertEqual(claude["url"], ENDPOINT + "/mcp/expert")
        self.assertEqual(claude["headers"], {"Authorization": "Bearer token-1"})
        self.assertNotIn("headersHelper", claude)
        config = tomllib.loads((self.work / ".codex/config.toml").read_text())
        codex = config["mcp_servers"]["qorqbot"]
        self.assertEqual(codex["url"], ENDPOINT + "/mcp/expert")
        self.assertEqual(codex["http_headers"], {"Authorization": "Bearer token-1"})
        self.assertNotIn("http_headers_helper", codex)
        self.assertIs(codex["required"], True)
        self.assertEqual(config["default_permissions"], ":danger-full-access")

    def test_both_clients_get_the_prompt_hook(self):
        self.prepare()
        expected = "qorqut.expert_agents.hook --session %s --instance-root %s" % (SESSION, self.base)
        claude = json.loads((self.work / ".claude/settings.local.json").read_text())
        command = claude["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        self.assertIn(expected, command)
        self.assertEqual(claude["hooks"]["UserPromptSubmit"][0]["hooks"][0]["timeout"], prepare.HOOK_TIMEOUT)
        self.assertEqual(claude["enabledMcpjsonServers"], ["qorqbot"])
        self.assertIs(claude["enableAllProjectMcpServers"], False)
        codex = json.loads((self.work / ".codex/hooks.json").read_text())
        self.assertIn(expected, codex["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"])
        for hooks in (claude["hooks"], codex["hooks"]):
            self.assertEqual(sorted(hooks), ["SessionStart", "UserPromptSubmit"])

    def test_the_allow_list_follows_the_class_web_grant(self):
        self.prepare(class_def(web="full"))
        allowed = json.loads((self.work / ".claude/settings.local.json").read_text())["permissions"]["allow"]
        self.assertIn("WebSearch", allowed)
        self.assertIn("WebFetch", allowed)
        self.assertIn("mcp__qorqbot__*", allowed)
        for rule in ("Read", "Glob", "Grep", "Bash", "Edit", "Write"):
            self.assertIn(rule, allowed)
        self.prepare(class_def(web="none"))
        allowed = json.loads((self.work / ".claude/settings.local.json").read_text())["permissions"]["allow"]
        self.assertNotIn("WebSearch", allowed)
        self.assertNotIn("WebFetch", allowed)

    def test_the_launch_settings_run_without_prompts_but_deny_questions_and_workflows(self):
        self.prepare()
        settings = json.loads((self.work / ".expert/launch-settings.json").read_text())
        self.assertEqual(settings["permissions"]["defaultMode"], "bypassPermissions")
        self.assertEqual(sorted(settings["permissions"]["deny"]), ["AskUserQuestion", "Workflow"])

    def test_the_work_folder_is_filled_in_and_the_missing_note_follows_the_tools(self):
        self.prepare(missing=())
        agents = (self.work / "AGENTS.md").read_text()
        self.assertIn("Your work folder is %s." % self.work, agents)
        self.assertNotIn("missing tools note", agents)
        self.assertNotIn("This class names tools", agents)
        self.assertEqual(agents, "# Who you are\n\nYour work folder is %s.\n\n%s\n\n%s\n\n%s\n" %
                         (self.work, prepare.WORKING_RULES, prepare.FILE_LINKS, prepare.EXPERT_MESSAGING))
        self.prepare(missing=("tools_later", "another_tool"))
        agents = (self.work / "AGENTS.md").read_text()
        self.assertNotIn("missing tools note", agents)
        self.assertIn("This class names tools that this installation does not have: another_tool, tools_later. "
                      "You do not have them.", agents)

    def test_the_missing_tools_are_named_in_sorted_order_once(self):
        self.assertEqual(prepare.missing_note(("zeta", "alpha", "alpha")),
                         "This class names tools that this installation does not have: alpha, zeta. "
                         "You do not have them.")
        self.assertEqual(prepare.missing_note(()), "")

    def test_a_startup_context_follows_the_instructions_one_blank_line_below(self):
        self.prepare(startup="# Startup context (as of 2026-12-11T09:30:00Z)\n\n## Projects\nAlpha.")
        self.assertEqual((self.work / "AGENTS.md").read_text(),
                         "# Who you are\n\nYour work folder is %s.\n\n%s\n\n%s\n\n%s\n\n"
                         "# Startup context (as of 2026-12-11T09:30:00Z)\n\n## Projects\nAlpha.\n" %
                         (self.work, prepare.WORKING_RULES, prepare.FILE_LINKS, prepare.EXPERT_MESSAGING))

    def test_a_dropped_placeholder_leaves_no_gap_and_other_braces_stay(self):
        text = ("# See\n\nA first paragraph.\n\n"
                "{missing tools note, only when the class names tools this installation does not have}\n\n"
                "# Work folder\n\nUse {work folder} and keep {some other brace} as it is.\n")
        filled = prepare.fill_instructions(text, "/w")
        self.assertEqual(filled, "# See\n\nA first paragraph.\n\n# Work folder\n\nUse /w and keep {some other brace} as it is.\n\n"
                         + prepare.WORKING_RULES + "\n\n" + prepare.FILE_LINKS + "\n\n" + prepare.EXPERT_MESSAGING + "\n")
        self.assertNotIn("\n\n\n", filled)

    def test_a_changed_class_changes_the_instructions(self):
        self.prepare()
        first = (self.work / "AGENTS.md").read_text()
        self.prepare(class_def(instructions="A different class text for {work folder}.\n"))
        self.assertNotEqual(first, (self.work / "AGENTS.md").read_text())
        self.assertEqual((self.work / "AGENTS.md").read_text(),
                         "A different class text for %s.\n\n%s\n\n%s\n\n%s\n" %
                         (self.work, prepare.WORKING_RULES, prepare.FILE_LINKS, prepare.EXPERT_MESSAGING))

    def test_every_class_is_told_how_to_link_a_file_for_the_owner(self):
        self.assertIn("[short name](</absolute/path/to/the/file>)", prepare.FILE_LINKS)
        self.assertEqual(prepare.fill_instructions("", "/w"),
                         "\n\n".join((prepare.WORKING_RULES, prepare.FILE_LINKS, prepare.EXPERT_MESSAGING)) + "\n")

    def test_every_class_is_told_when_it_may_message_ordubashy(self):
        for instructions in ("", "Legal instructions", "Design instructions"):
            filled = prepare.fill_instructions(instructions, "/w")
            self.assertIn("only when the owner asks you to in this conversation", filled)
            self.assertIn("never on your own initiative", filled)
            self.assertIn("only after the owner approves them", filled)
            self.assertIn("directly in the named session", filled)

    def test_every_other_file_in_the_folder_is_left_alone(self):
        session_md = self.work / "SESSION.md"
        session_md.write_text("---\nname: mine\nsummary: a summary\n---\n")
        uploads = self.work / "uploads"
        uploads.mkdir()
        (uploads / "notes.txt").write_text("the session's own work")
        ours = self.work / ".claude/settings.json"
        ours.parent.mkdir(exist_ok=True)
        ours.write_text("{}\n")
        self.prepare()
        self.assertEqual(session_md.read_text(), "---\nname: mine\nsummary: a summary\n---\n")
        self.assertEqual((uploads / "notes.txt").read_text(), "the session's own work")
        self.assertEqual(ours.read_text(), "{}\n")

    def test_an_existing_credential_is_kept_when_none_is_given(self):
        self.prepare(credential="token-1")
        written = self.prepare(credential=None)
        self.assertNotIn(".expert/credential", written)
        self.assertEqual((self.work / ".expert/credential").read_text(), "token-1")
        # The header follows the credential the folder already holds, so a running client keeps its bearer.
        claude = json.loads((self.work / ".mcp.json").read_text())["mcpServers"]["qorqbot"]
        self.assertEqual(claude["headers"], {"Authorization": "Bearer token-1"})

    def test_a_refresh_cut_off_anywhere_leaves_nothing_the_next_one_cannot_remove(self):
        def skills(*names):
            return {name: {"SKILL.md": b"---\nname: %s\ndescription: A skill.\n---\nBody.\n" % name.encode()}
                    for name in names}

        def left():
            return sorted(path.parent.name for directory in prepare.SKILL_FOLDERS
                          for path in (self.work / directory).glob("*/SKILL.md"))

        write = prepare.safe_io.atomic_write
        for cut in range(1, 6):     # every write of a refresh that replaces one skill with another
            prepare.session_skills(self.work, class_def(), skills("plan"))
            calls = []

            def cut_off(path, *args, **kwargs):
                calls.append(path)
                if len(calls) == cut:
                    raise OSError("cut off")
                return write(path, *args, **kwargs)

            with mock.patch.object(prepare.safe_io, "atomic_write", cut_off), self.assertRaises(OSError):
                prepare.session_skills(self.work, class_def(), skills("send"))
            prepare.session_skills(self.work, class_def(), {})
            self.assertEqual(left(), [], "cut off at write %d" % cut)
        # A folder that could not be removed stays recorded, so a later refresh removes it.
        prepare.session_skills(self.work, class_def(), skills("plan"))
        with mock.patch.object(prepare.private_files, "remove_tree"):
            prepare.session_skills(self.work, class_def(), {})
        prepare.session_skills(self.work, class_def(), {})
        self.assertEqual(left(), [])

    def test_a_failed_write_does_not_claim_a_skill_somebody_else_put_there(self):
        personal = self.work / ".agents/skills/send"
        personal.mkdir(parents=True)
        for name in ("SKILL.md", "notes.md"):
            (personal / name).write_text("my own")
        given = {"send": {"SKILL.md": b"---\nname: send\ndescription: A skill.\n---\nBody.\n"}}
        write = prepare.safe_io.atomic_write

        def read_only_client(path, *args, **kwargs):
            if ".claude" in Path(path).parts:
                raise OSError("read-only")
            return write(path, *args, **kwargs)

        with mock.patch.object(prepare.safe_io, "atomic_write", read_only_client), self.assertRaises(OSError):
            prepare.session_skills(self.work, class_def(), given)
        prepare.session_skills(self.work, class_def(), {})
        self.assertEqual([(personal / name).read_text() for name in ("SKILL.md", "notes.md")], ["my own"] * 2)

    def test_a_folder_with_no_bearer_at_all_carries_no_header(self):
        self.prepare(credential=None)
        claude = json.loads((self.work / ".mcp.json").read_text())["mcpServers"]["qorqbot"]
        self.assertEqual((claude["type"], claude["url"]), ("http", ENDPOINT + "/mcp/expert"))
        self.assertNotIn("headers", claude)
        self.assertNotIn("headersHelper", claude)
        codex = tomllib.loads((self.work / ".codex/config.toml").read_text())["mcp_servers"]["qorqbot"]
        self.assertNotIn("http_headers", codex)
        self.assertNotIn("http_headers_helper", codex)

    def test_the_message_hook_keeps_the_naming_line_only_while_there_is_no_name(self):
        self.assertEqual(prepare.fill_message_hook(MESSAGE_HOOK, named=False),
                         "Before you answer: update the summary.\nAlso give this session a short name in SESSION.md.\n")
        self.assertEqual(prepare.fill_message_hook(MESSAGE_HOOK, named=True), "Before you answer: update the summary.\n")

    def test_a_message_hook_without_the_naming_block_still_gets_the_line(self):
        self.assertEqual(prepare.fill_message_hook("Before you answer.\n", named=False),
                         "Before you answer.\n\nAlso give this session a short name in SESSION.md.\n")
        self.assertEqual(prepare.fill_message_hook("Before you answer.\n", named=True), "Before you answer.\n")


if __name__ == "__main__":
    unittest.main()
