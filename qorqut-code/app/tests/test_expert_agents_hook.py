"""The prompt hook of an expert session (``expert_agents/hook.py``).

The hook reads the session's row from the installation's ``index.json`` and the class's ``message-hook.md``; it calls nothing
and needs no credential. Every fault answers with nothing, so the owner's message is never held.
"""

import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from qorqut.expert_agents import hook, prepare
from qorqut.expert_agents.access import GroupSkills

SESSION = "abc234"
CLASS = "business-planner"
MESSAGE_HOOK = ("Before you answer: update the summary in SESSION.md.\n"
                "{only while the session has no name: Also give this session a short name in SESSION.md.}\n")
PROMPT = {"hook_event_name": "UserPromptSubmit", "session_id": "aaaaaaaa-1111-4111-8111-111111111111", "prompt": "hello"}
FIRST, SECOND = "sha256:" + "a" * 64, "sha256:" + "b" * 64
APPLY = "Preferences apply in these skills: send. Open the skill before working in its area."
CHANGED = "Preferences changed in: send. Open that skill again before acting in its area."


class Folder(unittest.TestCase):
    """An installation folder with one class and its index."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="expert-hook-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        self.expert = self.base / "operations/expert-agents"
        self.classes = self.expert / "loaded-classes" / CLASS
        self.classes.mkdir(parents=True)
        (self.classes / "message-hook.md").write_text(MESSAGE_HOOK)
        self.write_index([])

    def write_index(self, sessions, mode=0o600):
        path = self.expert / "index.json"
        path.write_text(json.dumps({"schema_version": 1, "sessions": sessions}))
        os.chmod(path, mode)

    def row(self, **fields):
        row = {"id": SESSION, "class": CLASS, "name": "", "name_by": None, "summary": "", "archived": False}
        row.update(fields)
        return row


class Hook(Folder):
    def test_a_session_without_a_name_is_asked_to_name_itself(self):
        self.write_index([self.row()])
        found = hook.text(PROMPT, SESSION, self.base)
        self.assertIn("update the summary", found)
        self.assertIn("Also give this session a short name in SESSION.md.", found)
        self.assertNotIn("{", found)

    def test_a_named_session_gets_the_hook_text_alone(self):
        self.write_index([self.row(name="Q1 planning", name_by="owner")])
        found = hook.text(PROMPT, SESSION, self.base)
        self.assertEqual(found, "Before you answer: update the summary in SESSION.md.")

    def test_another_event_or_an_unknown_session_gets_nothing(self):
        self.write_index([self.row()])
        self.assertEqual(hook.text({"hook_event_name": "SessionStart"}, SESSION, self.base), "")
        self.assertEqual(hook.text(PROMPT, "zzz999", self.base), "")
        self.assertEqual(hook.answer(PROMPT, "zzz999", self.base), {})

    def test_a_missing_or_unreadable_index_answers_nothing(self):
        self.assertEqual(hook.answer(PROMPT, SESSION, self.base), {})
        (self.expert / "index.json").write_text("not json")
        self.assertEqual(hook.answer(PROMPT, SESSION, self.base), {})
        (self.expert / "index.json").write_text(json.dumps({"schema_version": 1, "sessions": "nonsense"}))
        self.assertEqual(hook.answer(PROMPT, SESSION, self.base), {})

    def test_an_index_written_without_private_permissions_is_still_read(self):
        self.write_index([self.row()], mode=0o644)
        self.assertIn("Also give this session a short name", hook.text(PROMPT, SESSION, self.base))

    def test_a_missing_class_file_answers_nothing(self):
        self.write_index([self.row(**{"class": "gone"})])
        self.assertEqual(hook.answer(PROMPT, SESSION, self.base), {})

    def test_leftover_message_spool_files_are_not_delivered_or_moved(self):
        self.write_index([self.row()])
        pending = self.expert / "messages" / CLASS
        pending.mkdir(parents=True)
        path = pending / "one.json"
        path.write_text(json.dumps({"message": "Legacy spooled message"}))
        os.chmod(path, 0o600)
        found = hook.text(PROMPT, SESSION, self.base)
        self.assertIn("update the summary", found)
        self.assertNotIn("Legacy spooled message", found)
        self.assertTrue(path.exists())
        self.assertFalse((pending / "delivered").exists())

    def test_run_answers_one_json_object_and_never_fails(self):
        self.write_index([self.row()])
        out = io.StringIO()
        self.assertEqual(hook.run(io.StringIO(json.dumps(PROMPT)), session_id=SESSION, instance_root=self.base, out=out), 0)
        answer = json.loads(out.getvalue())
        self.assertEqual(answer["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("Also give this session a short name", answer["hookSpecificOutput"]["additionalContext"])
        for broken in ("", "[]", "{", "x" * (hook.MAX_INPUT + 1)):
            out = io.StringIO()
            self.assertEqual(hook.run(io.StringIO(broken), session_id=SESSION, instance_root=self.base, out=out), 0)
            self.assertEqual(json.loads(out.getvalue()), {})


class OwnerRules(Folder):
    """The rule line, from the snapshot the service's own skill write leaves in the work folder."""

    def setUp(self):
        super().setUp()
        self.write_index([self.row(name="Q1", name_by="owner")])
        self.work = self.expert / "work" / CLASS / SESSION
        self.work.mkdir(parents=True)

    def give(self, **rules):
        skills = {name: {"SKILL.md": b"---\nname: %s\ndescription: d\n---\n" % name.encode()} for name in rules}
        prepare.session_skills(self.work, SimpleNamespace(),
                               GroupSkills(skills, {name: digest for name, digest in rules.items() if digest}))

    def told(self, event="UserPromptSubmit", conversation="one", source=None, *, runtime="claude-code"):
        given = {"hook_event_name": event, "session_id": conversation, **({"source": source} if source else {})}
        out = io.StringIO()
        hook.run(io.StringIO(json.dumps(given)), session_id=SESSION, instance_root=self.base, out=out, runtime=runtime)
        found = json.loads(out.getvalue())
        if not found:
            return ""
        self.assertEqual(found["hookSpecificOutput"]["hookEventName"], event)
        return found["hookSpecificOutput"]["additionalContext"]

    def test_each_conversation_is_told_of_a_change_once(self):
        message = "Before you answer: update the summary in SESSION.md."
        self.give(send=FIRST, plan=None)
        self.assertEqual(self.told("SessionStart", source="startup"), APPLY)
        self.assertEqual(self.told("SessionStart", "two", "startup"), APPLY)
        self.assertEqual(self.told(), message)
        self.give(send=SECOND, plan=None)
        self.assertEqual(self.told(), message + "\n\n" + CHANGED)
        self.assertEqual(self.told(), message)
        self.assertEqual(self.told(conversation="two"), message + "\n\n" + CHANGED)
        self.give(send=None, plan=None)
        self.assertEqual(self.told(), message + "\n\n" + CHANGED)

    def test_a_resume_tells_a_change_and_another_start_leaves_it_to_the_message(self):
        self.give(send=FIRST)
        self.told("SessionStart", source="startup")
        self.give(send=SECOND)
        self.assertEqual(self.told("SessionStart", source="startup"), APPLY)
        self.assertIn(CHANGED, self.told())
        self.give(send=FIRST)
        self.assertEqual(self.told("SessionStart", source="compact"), CHANGED)
        self.assertNotIn("Preferences ", self.told())
        self.assertEqual(self.told("SessionStart", source="resume"), APPLY)

    def test_a_skill_no_longer_granted_is_not_named(self):
        self.give(send=FIRST, plan=FIRST)
        self.told("SessionStart", source="startup")
        self.give(send=FIRST)
        self.assertNotIn("Preferences ", self.told())

    def test_a_record_that_cannot_be_used_never_costs_the_message(self):
        message = "Before you answer: update the summary in SESSION.md."
        self.assertEqual(self.told(), message)
        self.give(send=FIRST)
        snapshot = self.work / prepare.RULES_SNAPSHOT
        snapshot.write_text("not json")
        self.assertEqual(self.told(), message)
        self.give(send=FIRST)
        self.told()
        (record,) = (self.work / hook.DELIVERED_DIRECTORY).iterdir()
        record.write_text('{"rules": []}')
        self.assertEqual(self.told(), message + "\n\n" + CHANGED)
        self.assertEqual(self.told(), message)

    def preferences(self, body):
        given = GroupSkills()
        given.preferences = body
        prepare.session_skills(self.work, SimpleNamespace(), given)

    def start_file(self, body):
        (self.work / "AGENTS.md").write_text(prepare.fill_instructions("Work.", self.work, preferences=body))

    def test_changed_preferences_reach_a_conversation_that_does_not_hold_them_once(self):
        message = "Before you answer: update the summary in SESSION.md."
        now = "The owner's preferences changed. They now read:\n\nLong lists."
        self.preferences("Short lists.")
        self.start_file("Short lists.")
        self.assertEqual(self.told("SessionStart", source="startup"), "")
        self.assertEqual(self.told(), message)
        self.preferences("Long lists.")
        self.assertEqual(self.told(), message + "\n\n" + now)
        self.assertEqual(self.told(), message)
        self.assertEqual(self.told("SessionStart", source="resume"), "")
        # Started while the instruction file still holds the earlier text, and after it was written again.
        self.assertEqual(self.told("SessionStart", "two", "startup"), now)
        self.assertEqual(self.told(conversation="two"), message)
        self.start_file("Long lists.")
        self.assertEqual(self.told("SessionStart", "three", "startup"), "")
        self.assertEqual(self.told(conversation="three"), message)

    def test_after_a_compaction_codex_gets_the_preferences_again_and_claude_code_reads_its_instruction_file(self):
        self.preferences("Short lists.")
        self.start_file("Short lists.")
        self.told("SessionStart", "codex", "startup", runtime="codex")
        self.told("SessionStart", "claude", "startup")
        self.preferences("Long lists.")
        self.start_file("Long lists.")
        self.assertEqual(self.told("SessionStart", "codex", "compact", runtime="codex"),
                         "The owner's preferences changed. They now read:\n\nLong lists.")
        self.assertEqual(self.told("SessionStart", "claude", "compact"), "")
        program = prepare.hook_program(SESSION, self.base, "codex")    # the command Codex runs names the client
        with mock.patch.object(hook, "run", return_value=0) as run:
            hook.main(program[program.index("--session"):])
        self.assertEqual(run.call_args.kwargs["runtime"], "codex")

    def test_long_preferences_are_named_by_the_file_that_holds_them(self):
        message = "Before you answer: update the summary in SESSION.md."
        long = "Prefer this. " * 300
        self.preferences("Short.")
        self.start_file("Short.")
        self.told("SessionStart", source="startup")
        self.preferences(long)
        path = self.work / prepare.PREFERENCES_FILE
        self.assertEqual(self.told(),
                         message + "\n\nThe owner's preferences changed. Read them before acting: " + str(path))
        self.assertEqual(path.read_text(), long)
        self.assertEqual(self.told(), message)

    def test_many_names_are_counted_within_the_limit(self):
        line = hook.notice(["skill-%03d" % number for number in range(100)], start=False)
        self.assertLessEqual(len(line), 400)
        self.assertRegex(line, r"\+\d+ more\. ")


if __name__ == "__main__":
    unittest.main()
