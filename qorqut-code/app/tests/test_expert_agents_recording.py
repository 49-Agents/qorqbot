"""``Recorder`` (``expert_agents/recording.py``) on temporary client homes: no real home, service or client is touched.

Every conversation is a client's own file in a home a test made, and the archive is the real one, below the installation
folder the test made. The clock is the test's, so a pause or a throttle is waited out without sleeping.
"""

import datetime
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from qorqut.composition.assembly import host_assembly
from qorqut.expert_agents import found as found_module
from qorqut.expert_agents.recording import Recorder
from qorqut.instance_paths import InstancePaths
from qorqut.native_archive import TranscriptArchive
from qorqut.service.changes import ChangeFeed
from qorqut_operations.storage.database import Database

CLASS = "business-planner"
SESSION = "abc234"
CLAUDE_CONV = "11111111-1111-4111-8111-111111111111"
CODEX_CONV = "01a00000-1111-7111-8111-111111111111"
BAD_CONV = "22222222-2222-4222-8222-222222222222"
AT = "2026-12-15T10:00:00.000Z"
LATER = "2026-12-15T10:00:30.000Z"


def recent_day(offset=0):
    value = datetime.date.today() - datetime.timedelta(days=offset)
    return (value.year, value.month, value.day)


# -- the clients' own files, in the homes a test made -------------------------------------------------------------------

def claude_file(home, cwd, conversation, records):
    folder = Path(home) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (conversation + ".jsonl")
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


def codex_file(home, cwd, conversation, records, day=None):
    year, month, one_day = day or recent_day()
    folder = Path(home) / "sessions" / str(year) / ("%02d" % month) / ("%02d" % one_day)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ("rollout-%d-%02d-%02dT10-00-00-%s.jsonl" % (year, month, one_day, conversation))
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


def claude_records(cwd, conversation, *, model="claude-sonnet-5", effort="high", at=AT):
    """One Claude Code conversation as that client writes it: its account and route, then a message and a reply."""
    return [
        {"type": "session-owner", "sessionId": conversation, "cwd": str(cwd), "accountUuid": "acct-1"},
        {"type": "api-request-route", "sessionId": conversation, "cwd": str(cwd), "provider": "anthropic"},
        {"type": "user", "sessionId": conversation, "cwd": str(cwd), "timestamp": at,
         "message": {"role": "user", "content": [{"type": "text", "text": "Plan the quarter"}]}},
        {"type": "assistant", "sessionId": conversation, "cwd": str(cwd), "timestamp": at, "effort": effort,
         "message": {"role": "assistant", "model": model, "content": [{"type": "text", "text": "Working"}]}},
    ]


def codex_records(cwd, conversation, *, model="gpt-5.1-codex", effort="medium", at=AT):
    """One Codex conversation: the session's metadata, the turn's model and effort, a message and a reply."""
    return [
        {"type": "session_meta", "timestamp": at,
         "payload": {"id": conversation, "cwd": str(cwd), "model_provider": "openai"}},
        {"type": "turn_context", "timestamp": at, "payload": {"model": model, "effort": effort, "cwd": str(cwd)}},
        {"type": "event_msg", "timestamp": at, "payload": {"type": "user_message", "message": "Plan the quarter"}},
        {"type": "response_item", "timestamp": at,
         "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Plan"}]}},
        {"type": "response_item", "timestamp": at,
         "payload": {"type": "message", "role": "assistant", "phase": "final_answer",
                     "content": [{"type": "output_text", "text": "Done"}]}},
    ]


def reply(cwd, conversation, *, model="claude-sonnet-5", effort="high", at=LATER):
    return {"type": "assistant", "sessionId": conversation, "cwd": str(cwd), "timestamp": at, "effort": effort,
            "message": {"role": "assistant", "model": model, "content": []}}


def append(path, record):
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")


class Counted(TranscriptArchive):
    """The archive that says how often a conversation is captured."""

    calls = []

    def capture(self, binding, **options):
        Counted.calls.append(binding.archive_id)
        return super().capture(binding, **options)


class Fixture(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="expert-recording-")).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        self.base = base
        self.root = base / "operations" / "expert-agents"
        self.work = self.root / "work" / CLASS / SESSION
        self.work.mkdir(parents=True)
        self.claude, self.codex = base / "claude", base / "codex"
        for home in (self.claude, self.codex):
            home.mkdir()
        self.homes = [(found_module.CLAUDE, str(self.claude), True), (found_module.CODEX, str(self.codex), True)]
        self.rows = []
        self.now = 0.0

    def recorder(self, **options):
        return Recorder(self.root, homes=lambda: self.homes, rows=lambda: self.rows, clock=lambda: self.now, **options)

    def lineage(self, provider, conversation):
        return self.root / "transcripts" / provider / conversation

    def info(self, provider, conversation):
        return json.loads((self.lineage(provider, conversation) / "info.json").read_text())


class Captured(Fixture):
    """The conversations that exist are brought in at the first run, and each one is kept byte for byte."""

    def test_a_claude_and_a_codex_conversation_in_the_main_folder_and_in_a_class_folder_are_kept(self):
        other = "33333333-3333-4333-8333-333333333333"
        other_codex = "01a00000-1111-7111-8111-11111111111a"
        files = {
            ("claude", CLAUDE_CONV): claude_file(self.claude, self.root, CLAUDE_CONV,
                                                 claude_records(self.root, CLAUDE_CONV)),
            ("claude", other): claude_file(self.claude, self.work, other, claude_records(self.work, other)),
            # A Codex conversation from long before the finder's own window: the first run still brings it in.
            ("codex", CODEX_CONV): codex_file(self.codex, self.work, CODEX_CONV, codex_records(self.work, CODEX_CONV),
                                              day=recent_day(400)),
            ("codex", other_codex): codex_file(self.codex, self.root, other_codex,
                                               codex_records(self.root, other_codex)),
        }
        self.recorder().step()
        for (provider, conversation), source in files.items():
            with self.subTest(provider=provider, conversation=conversation):
                self.assertEqual((self.lineage(provider, conversation) / "payload.raw").read_bytes(),
                                 source.read_bytes())

    def test_a_claude_and_a_codex_conversation_are_captured_again_once_they_are_quiet(self):
        claude = claude_file(self.claude, self.root, CLAUDE_CONV, claude_records(self.root, CLAUDE_CONV))
        codex = codex_file(self.codex, self.work, CODEX_CONV, codex_records(self.work, CODEX_CONV))
        recorder = self.recorder()
        recorder.step()
        sources = {"claude": claude, "codex": codex}
        payloads = {provider: self.lineage(provider, conversation_id) / "payload.raw"
                    for provider, conversation_id in (("claude", CLAUDE_CONV), ("codex", CODEX_CONV))}
        for provider, source in sources.items():
            self.assertEqual(payloads[provider].read_bytes(), source.read_bytes())
        append(claude, reply(self.root, CLAUDE_CONV))
        append(codex, {"type": "response_item", "timestamp": LATER,
                       "payload": {"type": "message", "role": "assistant", "phase": "final_answer",
                                   "content": [{"type": "output_text", "text": "more"}]}})
        self.now = 1.0
        recorder.step()
        for provider, source in sources.items():
            self.assertNotEqual(payloads[provider].stat().st_size, source.stat().st_size)   # still growing
        self.now = 6.0
        recorder.step()
        for provider, source in sources.items():
            self.assertEqual(payloads[provider].read_bytes(), source.read_bytes())

    def test_a_turn_cut_off_in_the_middle_and_a_tool_result_are_kept(self):
        source = claude_file(self.claude, self.root, CLAUDE_CONV, claude_records(self.root, CLAUDE_CONV))
        with open(source, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(reply(self.root, CLAUDE_CONV)))        # its line is not finished: the turn was cut off
        results = source.parent / CLAUDE_CONV / "tool-results"
        results.mkdir(parents=True)
        (results / "one.json").write_text('[{"type": "text", "text": "a long result"}]')
        recorder = self.recorder()
        recorder.step()
        payload = self.lineage("claude", CLAUDE_CONV) / "payload.raw"
        self.assertEqual(payload.read_bytes(), source.read_bytes())
        self.assertEqual((self.lineage("claude", CLAUDE_CONV) / "tool-results" / "one.json").read_bytes(),
                         (results / "one.json").read_bytes())
        with open(source, "a", encoding="utf-8") as stream:
            stream.write("\n")                                             # the record is finished later
        self.now = 31.0
        recorder.step()
        self.assertEqual(payload.read_bytes(), source.read_bytes())

    def test_a_failing_conversation_does_not_stop_another_and_is_tried_again(self):
        # The file names another conversation: the archive refuses it, and the other one is kept all the same.
        bad = claude_file(self.claude, self.root, BAD_CONV, claude_records(self.root, CLAUDE_CONV))
        good = claude_file(self.claude, self.root, CLAUDE_CONV, claude_records(self.root, CLAUDE_CONV))
        recorder = self.recorder()
        recorder.step()
        self.assertFalse((self.lineage("claude", BAD_CONV) / "payload.raw").exists())
        self.assertFalse((self.lineage("claude", BAD_CONV) / "info.json").exists())
        self.assertEqual((self.lineage("claude", CLAUDE_CONV) / "payload.raw").read_bytes(), good.read_bytes())
        # It is tried again after its pause, and kept once its own file says which conversation it is.
        self.now = 31.0
        claude_file(self.claude, self.root, BAD_CONV, claude_records(self.root, BAD_CONV))
        recorder.step()
        self.assertEqual((self.lineage("claude", BAD_CONV) / "payload.raw").read_bytes(), bad.read_bytes())

    def test_a_conversation_first_seen_without_a_message_is_kept_once_it_has_one(self):
        account, route, typed, answer = claude_records(self.root, CLAUDE_CONV)
        source = claude_file(self.claude, self.root, CLAUDE_CONV, [account, route])
        recorder = self.recorder()
        recorder.step()
        self.assertFalse(self.lineage("claude", CLAUDE_CONV).exists())
        append(source, typed)
        append(source, answer)
        recorder.step()
        self.assertEqual((self.lineage("claude", CLAUDE_CONV) / "payload.raw").read_bytes(), source.read_bytes())

    def test_an_unchanged_conversation_is_not_read(self):
        claude_file(self.claude, self.root, CLAUDE_CONV, claude_records(self.root, CLAUDE_CONV))
        Counted.calls = []
        recorder = self.recorder(archive_factory=Counted)
        recorder.step()
        self.assertEqual(Counted.calls, ["claude:" + CLAUDE_CONV])
        self.now = 10.0                                    # inside the throttle: nothing may read the file again
        recorder.step()
        self.assertEqual(Counted.calls, ["claude:" + CLAUDE_CONV])


class Info(Fixture):
    """``info.json``: what the conversation is, and what made its replies."""

    def setUp(self):
        super().setUp()
        self.rows = [{"id": SESSION, "client": "claude", "conversation_id": CLAUDE_CONV, "class": CLASS,
                      "group": None, "name": "Quarter"}]

    def test_the_info_names_the_type_and_the_name_and_a_model_and_effort_switch_gives_two_stretches(self):
        source = claude_file(self.claude, self.work, CLAUDE_CONV, claude_records(self.work, CLAUDE_CONV))
        recorder = self.recorder()
        recorder.step()
        info = self.info("claude", CLAUDE_CONV)
        self.assertEqual(info["conversation_id"], CLAUDE_CONV)
        self.assertEqual(info["client"], "claude-code")
        self.assertEqual(info["expert_type"], CLASS)
        self.assertEqual((info["session_id"], info["session_name"]), (SESSION, "Quarter"))
        self.assertEqual(info["work_folder"], str(self.work))
        self.assertEqual((info["first_message_at"], info["last_message_at"]),
                         ("2026-12-15T10:00:00.000000Z", "2026-12-15T10:00:00.000000Z"))
        self.assertEqual([(stretch["model"], stretch["effort"], stretch["replies"]) for stretch in info["made_with"]],
                         [("claude-sonnet-5", "high", 1)])
        self.assertEqual(info["made_with"][0]["account"], "acct-1")
        self.assertEqual(info["made_with"][0]["provider"], "anthropic")
        self.assertEqual((self.lineage("claude", CLAUDE_CONV) / "info.json").stat().st_mode & 0o777, 0o600)
        # Another model and another effort, twice: two stretches, one reply and then two. Claude Code writes the second reply
        # in two records, and a line of its own ("Login expired"), which is no reply.
        for message_id in ("msg-1", "msg-2", "msg-2"):
            record = reply(self.work, CLAUDE_CONV, model="claude-opus-9", effort="low")
            record["message"]["id"] = message_id
            append(source, record)
        append(source, reply(self.work, CLAUDE_CONV, model="<synthetic>", effort=None))
        self.now = 31.0
        recorder.step()
        self.assertEqual([(stretch["model"], stretch["effort"], stretch["replies"])
                          for stretch in self.info("claude", CLAUDE_CONV)["made_with"]],
                         [("claude-sonnet-5", "high", 1), ("claude-opus-9", "low", 2)])

    def test_a_rename_and_a_move_change_the_info_and_nothing_else_writes_it(self):
        claude_file(self.claude, self.work, CLAUDE_CONV, claude_records(self.work, CLAUDE_CONV))
        recorder = self.recorder()
        recorder.step()
        note = self.lineage("claude", CLAUDE_CONV) / "info.json"
        self.rows[0]["name"] = "Q1 planning"
        recorder.step()
        self.assertEqual(self.info("claude", CLAUDE_CONV)["session_name"], "Q1 planning")
        self.rows[0]["group"] = "legal"
        recorder.step()
        self.assertEqual(self.info("claude", CLAUDE_CONV)["expert_type"], "legal")
        self.assertTrue((self.lineage("claude", CLAUDE_CONV) / "payload.raw").is_file())
        kept = note.stat().st_ino
        self.now = 10.0
        recorder.step()                                    # nothing changed: the note is not written again
        self.assertEqual(note.stat().st_ino, kept)


class Isolation(unittest.TestCase):
    """Nothing recorded here reaches the database the Learning Applier and the Watcher read."""

    def test_no_row_of_a_recorded_conversation_reaches_native_captures_or_native_sessions(self):
        base = Path(tempfile.mkdtemp(prefix="expert-recording-db-")).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        paths = InstancePaths(base / "instance", {})
        database = Database(paths.database, assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(database.close)
        home = base / "claude"
        home.mkdir()
        paths.expert_agents.mkdir(parents=True)
        source = claude_file(home, paths.expert_agents, CLAUDE_CONV, claude_records(paths.expert_agents, CLAUDE_CONV))
        Recorder(paths.expert_agents, homes=lambda: [(found_module.CLAUDE, str(home), True)], rows=lambda: [],
                 clock=lambda: 0.0).step()
        self.assertEqual((paths.expert_agents / "transcripts/claude" / CLAUDE_CONV / "payload.raw").read_bytes(),
                         source.read_bytes())
        with database.read() as uow:
            for table in ("native_captures", "native_sessions", "native_replies", "native_owner_turns"):
                self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0, table)


if __name__ == "__main__":
    unittest.main()