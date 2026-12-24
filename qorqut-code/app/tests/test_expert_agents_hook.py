"""The prompt hook of an expert session (``expert_agents/hook.py``).

The hook reads the session's row from the installation's ``index.json`` and the class's ``message-hook.md``; it calls nothing
and needs no credential. Every fault answers with nothing, so the owner's message is never held.
"""
import isolated_cli_environment  # noqa: F401 - the hook reads nothing outside the installation it is given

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

    def test_approved_messages_are_delivered_once_to_the_next_session_of_the_class(self):
        self.write_index([self.row(), self.row(id="xyz456"), self.row(id="other1", **{"class": "legal"})])
        pending = self.expert / "messages" / CLASS
        pending.mkdir(parents=True)
        for name, message in (("one.json", "First message"), ("two.json", "Second message")):
            path = pending / name
            path.write_text(json.dumps({"message": message}))
            os.chmod(path, 0o600)
        self.assertNotIn("First message", hook.text(PROMPT, "other1", self.base))
        self.assertTrue((pending / "one.json").exists())
        first = hook.answer(PROMPT, "xyz456", self.base)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Message from Ordubashy, approved by the owner:\nFirst message", first)
        self.assertIn("Message from Ordubashy, approved by the owner:\nSecond message", first)
        self.assertNotIn("First message", hook.text(PROMPT, SESSION, self.base))
        kept = sorted((pending / "delivered").glob("*.json"))
        self.assertEqual(len(kept), 2)
        self.assertTrue(all(".xyz456." in path.name for path in kept))

    def test_delivery_does_not_depend_on_the_class_message_hook(self):
        self.write_index([self.row()])
        (self.classes / "message-hook.md").unlink()
        pending = self.expert / "messages" / CLASS
        pending.mkdir(parents=True)
        path = pending / "one.json"
        path.write_text(json.dumps({"message": "Approved reply"}))
        os.chmod(path, 0o600)
        self.assertIn("Approved reply", hook.text(PROMPT, SESSION, self.base))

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


CONVERSATION = "aaaaaaaa-1111-4111-8111-111111111111"
CODEX_CONVERSATION = "01a00000-1111-7111-8111-111111111111"


class KeptTranscript(unittest.TestCase):
    """At the end of a turn and of the session the client's transcript is copied into the work folder's ``transcripts/``."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="expert-keep-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        self.expert = self.base / "operations/expert-agents"
        self.work = self.expert / "work" / CLASS / SESSION
        self.work.mkdir(parents=True)
        (self.expert / "index.json").write_text(json.dumps({"schema_version": 1, "sessions": [
            {"id": SESSION, "class": CLASS, "name": "", "archived": False}]}))
        self.client = self.base / "client-home"
        self.client.mkdir()

    def transcript(self, name, text='{"type":"user"}\n'):
        path = self.client / name
        path.write_text(text)
        return path

    def stop(self, path, conversation=CONVERSATION, event="Stop"):
        return {"hook_event_name": event, "session_id": conversation, "transcript_path": str(path)}

    def test_a_claude_turn_end_keeps_the_conversation_in_the_work_folder(self):
        source = self.transcript(CONVERSATION + ".jsonl")
        self.assertEqual(hook.answer(self.stop(source), SESSION, self.base), {})
        kept = self.work / "transcripts" / source.name
        self.assertEqual(kept.read_text(), source.read_text())
        self.assertEqual(kept.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(path.name for path in kept.parent.iterdir()), [source.name])

    def test_a_codex_rollout_is_kept_at_session_end(self):
        source = self.transcript("rollout-2026-12-13T10-42-46-%s.jsonl" % CODEX_CONVERSATION)
        hook.answer(self.stop(source, CODEX_CONVERSATION, "SessionEnd"), SESSION, self.base)
        self.assertEqual((self.work / "transcripts" / source.name).read_text(), source.read_text())

    def test_a_later_turn_replaces_the_copy_and_an_unchanged_file_is_left_alone(self):
        source = self.transcript(CONVERSATION + ".jsonl")
        kept = hook.keep_transcript(self.stop(source), SESSION, self.base)
        with open(source, "a") as stream:
            stream.write('{"type":"assistant"}\n')
        hook.keep_transcript(self.stop(source), SESSION, self.base)
        self.assertEqual(kept.read_text(), source.read_text())
        inode = kept.stat().st_ino
        self.assertEqual(hook.keep_transcript(self.stop(source), SESSION, self.base), kept)
        self.assertEqual(kept.stat().st_ino, inode)

    def test_only_this_conversations_own_file_is_copied(self):
        other = self.transcript("bbbbbbbb-2222-4222-8222-222222222222.jsonl")
        secret = self.transcript("notes.txt")
        for event in (self.stop(other), self.stop(secret), self.stop("relative/%s.jsonl" % CONVERSATION),
                      {"hook_event_name": "Stop", "session_id": "../x", "transcript_path": str(secret)},
                      {"hook_event_name": "Stop", "session_id": CONVERSATION}):
            self.assertIsNone(hook.keep_transcript(event, SESSION, self.base))
        self.assertFalse((self.work / "transcripts").exists())

    def test_no_row_no_folder_or_no_file_keeps_nothing_and_never_fails(self):
        source = self.transcript(CONVERSATION + ".jsonl")
        self.assertIsNone(hook.keep_transcript(self.stop(source), "zzz999", self.base))
        missing = self.client / "cccccccc-1111-4111-8111-111111111111.jsonl"
        self.assertEqual(hook.answer(self.stop(missing, "cccccccc-1111-4111-8111-111111111111"), SESSION, self.base), {})
        shutil.rmtree(self.work)
        self.assertIsNone(hook.keep_transcript(self.stop(source), SESSION, self.base))
        out = io.StringIO()
        self.assertEqual(hook.run(io.StringIO(json.dumps(self.stop(source))), session_id=SESSION, instance_root=self.base,
                                  out=out), 0)
        self.assertEqual(json.loads(out.getvalue()), {})


if __name__ == "__main__":
    unittest.main()
