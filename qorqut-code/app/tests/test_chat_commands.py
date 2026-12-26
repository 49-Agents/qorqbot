from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from qorqut.native_chat import commands


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.home, self.agent = self.root / "home", self.root / "agent"

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_built_ins_per_client_say_where_their_result_appears(self):
        claude = {item["name"]: item["where"] for item in commands.catalog("claude")["commands"]}
        codex = {item["name"]: item["where"] for item in commands.catalog("codex")["commands"]}
        self.assertEqual((claude["/compact"], claude["/clear"], claude["/model"], claude["/resume"]),
                         ("qorqbot", "qorqbot", "unavailable", "unavailable"))
        self.assertEqual((codex["/compact"], codex["/clear"], codex["/new"], codex["/model"]),
                         ("qorqbot", "qorqbot", "unavailable", "chat"))
        names = {item["name"]: item for item in commands.catalog("codex")["commands"]}
        self.assertEqual(names["/compact"]["description"],
                         "Compact the conversation: the agent files its handoff and continues in a fresh conversation. Add a note to say what matters.")
        self.assertEqual(names["/clear"]["description"], "Start a fresh conversation. Nothing from this one is carried over.")
        self.assertEqual(commands.catalog("bash"), {"client": None, "commands": []})

    def test_terminal_catalog_is_unchanged(self):
        self.assertEqual(commands.catalog("claude", managed=False)["commands"], [
            {"name": name, "description": description, "where": where, "source": "built-in"}
            for name, description, where in commands.BUILT_IN_TERMINAL["claude"]])

    def test_session_command_reads_only_the_first_complete_word(self):
        for text, expected in (("/compact", "/compact"), ("/compact keep x", "/compact"), (" /CLEAR note", "/clear"),
                               ("/compacting", None), ("/clear/x", None), ("hello /clear", None), ("", None)):
            with self.subTest(text=text):
                self.assertEqual(commands.session_command(text), expected)

    def test_the_owners_commands_and_skills_are_added_for_claude(self):
        self.write(self.home / ".claude/commands/standup.md", "---\ndescription: Write my standup\n---\nDo it")
        self.write(self.home / ".claude/commands/git/sync.md", "# Sync the branch\nsteps")
        self.write(self.home / ".claude/skills/pdf/SKILL.md", "---\nname: pdf\ndescription: Read PDFs\n---\n")
        self.write(self.agent / ".claude/skills/qorqut-role-owner-focus/SKILL.md", "---\nname: qorqut-role-owner-focus\ndescription: x\n---\n")
        self.write(self.agent / ".claude/commands/compact.md", "Shadow attempt")
        found = {item["name"]: item for item in commands.catalog("claude", home=self.home, workspace=self.agent)["commands"]}
        self.assertEqual(found["/standup"]["description"], "Write my standup")
        self.assertEqual(found["/git:sync"]["description"], "Sync the branch")
        self.assertEqual((found["/pdf"]["source"], found["/pdf"]["where"]), ("skill", "chat"))
        self.assertNotIn("/qorqut-role-owner-focus", found)
        self.assertEqual(found["/compact"]["source"], "built-in")
        self.assertNotIn("/standup", {item["name"] for item in commands.catalog("codex", home=self.home)["commands"]})

    def test_with_a_client_folder_of_its_own_the_commands_are_read_there_and_not_in_the_owners_home(self):
        own = self.home / "qorqbot/instance/home/claude"
        self.write(self.home / ".claude/commands/standup.md", "The owner's own Claude Code command")
        self.write(own / "commands/release.md", "---\ndescription: Cut a release\n---\n")
        self.write(own / "skills/pdf/SKILL.md", "---\nname: pdf\ndescription: Read PDFs\n---\n")
        found = {item["name"]: item for item in commands.catalog("claude", home=self.home, claude_home=own)["commands"]}
        self.assertEqual((found["/release"]["description"], found["/pdf"]["source"]), ("Cut a release", "skill"))
        self.assertNotIn("/standup", found)


class CodexBuiltinTest(unittest.TestCase):
    def test_the_first_word_decides(self):
        for text in ("/compact", "/compact keep decisions", "  /compact\nkeep", "/COMPACT", "/model\tgpt-6", "/mcp  "):
            self.assertIn(commands.codex_builtin(text), {name for name, _, _ in commands.BUILT_IN["codex"]}, text)
        self.assertEqual(commands.codex_builtin("/Compact now"), "/compact")

    def test_other_text_is_not_a_command(self):
        for text in ("", "   ", "/", "/tmp/foo", "/tmp/foo /compact", "/model/x", "/compact:x", "/compactly", "//compact", "/ compact",
                     "hello /compact", "please /new", "/security-review", "~/compact", "compact"):
            self.assertIsNone(commands.codex_builtin(text), text)

    def test_it_reads_only_the_catalog_in_memory(self):
        with mock.patch.object(commands, "_read", side_effect=AssertionError("read a file")), \
                mock.patch.object(commands.Path, "home", side_effect=AssertionError("looked up a home")):
            self.assertEqual(commands.codex_builtin("/status"), "/status")


if __name__ == "__main__":
    unittest.main()
