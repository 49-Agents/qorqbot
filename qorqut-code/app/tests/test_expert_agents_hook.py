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

from qorqut.expert_agents import hook

SESSION = "abc234"
CLASS = "business-planner"
MESSAGE_HOOK = ("Before you answer: update the summary in SESSION.md.\n"
                "{only while the session has no name: Also give this session a short name in SESSION.md.}\n")
PROMPT = {"hook_event_name": "UserPromptSubmit", "session_id": "aaaaaaaa-1111-4111-8111-111111111111", "prompt": "hello"}


class Hook(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
