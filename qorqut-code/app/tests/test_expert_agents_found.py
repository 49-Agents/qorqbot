"""``FoundConversations`` (``expert_agents/found.py``) on temporary client homes: no real home, client or service is touched."""
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from qorqut.expert_agents import found as found_module
from qorqut.expert_agents.found import FoundConversations, Home, default_homes, relative_parts, within, work_class

CLASS = "business-planner"
SESSION = "abc234"
def _day(offset=0):
    value = datetime.date.today() - datetime.timedelta(days=offset)
    return (value.year, value.month, value.day)


TODAY = _day()


class Fixture(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="expert-found-")).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        self.base = base
        self.operations = base / "operations"
        self.root = self.operations / "expert-agents"
        self.root.mkdir(parents=True)
        self.claude = base / "claude"
        self.claude_b = base / "claude-b"
        self.codex = base / "codex"
        for home in (self.claude, self.claude_b, self.codex):
            home.mkdir(parents=True)
        self.homes = [(found_module.CLAUDE, str(self.claude), True),
                      (found_module.CLAUDE, str(self.claude_b), False),
                      (found_module.CODEX, str(self.codex), True)]
        self.finder = FoundConversations(self.root, homes=lambda: self.homes)

    # -- the clients' own layouts

    def claude_file(self, cwd, conversation, home=None, records=()):
        folder = Path(home or self.claude) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (conversation + ".jsonl")
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        return path

    def codex_file(self, cwd, conversation, day=None, home=None, records=()):
        day = day or TODAY
        folder = Path(home or self.codex) / "sessions" / "/".join(str(part) for part in day)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-{day[0]}-{day[1]:02d}-{day[2]:02d}T10-00-00-{conversation}.jsonl"
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        return path

    @staticmethod
    def typed(cwd, text="Plan the quarter", at="2026-12-15T10:00:00.000Z"):
        return {"type": "user", "cwd": str(cwd), "timestamp": at,
                "message": {"role": "user", "content": [{"type": "text", "text": text}]}}

    @staticmethod
    def assistant(cwd, model="claude-sonnet-5", at="2026-12-15T10:00:05.000Z"):
        return {"type": "assistant", "cwd": str(cwd), "timestamp": at,
                "message": {"role": "assistant", "model": model, "content": [{"type": "text", "text": "Working"}]}}

    def find(self, conversation_id):
        return [item for item in self.finder.scan() if item.conversation_id == conversation_id]

    # -- what it finds

    def test_it_finds_a_conversation_in_the_root_and_one_in_a_work_folder_from_two_homes(self):
        self.claude_file(self.root, "11111111-1111-4111-8111-111111111111",
                         records=[{"type": "agent-name", "agentName": "Quarter"},
                                  self.typed(self.root, "Plan the quarter"),
                                  self.assistant(self.root),
                                  {"type": "custom-title", "customTitle": "Quarter plan"}])
        work = self.root / "work" / CLASS / SESSION
        work.mkdir(parents=True)
        self.claude_file(work, "22222222-2222-4222-8222-222222222222", home=self.claude_b,
                         records=[self.typed(work, "Notes"), self.assistant(work, at="2026-12-15T11:00:00.000Z")])
        found = {item.conversation_id: item for item in self.finder.scan()}
        self.assertEqual(sorted(found), ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"])
        first = found["11111111-1111-4111-8111-111111111111"]
        self.assertEqual((first.client, first.cwd, first.home, first.default_home),
                         ("claude", str(self.root), str(self.claude), True))
        self.assertEqual((first.title, first.first_message, first.model),
                         ("Quarter plan", "Plan the quarter", "claude-sonnet-5"))
        self.assertEqual(first.last_active_at, "2026-12-15T10:00:05.000Z")
        self.assertTrue(Path(first.path).is_file())
        second = found["22222222-2222-4222-8222-222222222222"]
        self.assertEqual((second.cwd, second.home, second.default_home, second.title),
                         (str(work), str(self.claude_b), False, ""))
        self.assertEqual(second.first_message, "Notes")
        self.assertEqual(work_class(second.cwd, self.root), CLASS)
        self.assertIsNone(work_class(first.cwd, self.root))

    def test_a_conversation_outside_the_root_and_one_without_a_typed_message_are_left_out(self):
        outside = self.base / "elsewhere"
        self.claude_file(outside, "33333333-3333-4333-8333-333333333333",
                         records=[self.typed(outside), self.assistant(outside)])
        # Only the client's own records: a tool result, a sidechain, a meta record, a slash command and a reminder.
        self.claude_file(self.root, "44444444-4444-4444-8444-444444444444",
                         records=[{"type": "user", "cwd": str(self.root), "isMeta": True,
                                   "message": {"role": "user", "content": "meta"}},
                                  {"type": "user", "cwd": str(self.root), "isSidechain": True,
                                   "message": {"role": "user", "content": [{"type": "text", "text": "subagent"}]}},
                                  {"type": "user", "cwd": str(self.root),
                                   "message": {"role": "user", "content": [{"type": "tool_result", "content": "done"}]}},
                                  {"type": "user", "cwd": str(self.root),
                                   "message": {"role": "user", "content": [{"type": "text", "text": "<command-name>/x</command-name>"}]}},
                                  {"type": "user", "cwd": str(self.root),
                                   "message": {"role": "user", "content": [{"type": "text", "text": "<system-reminder>no</system-reminder>"}]}}])
        self.assertEqual(self.finder.scan(), [])

    def test_a_scan_places_each_folder_once_however_many_conversations_name_it(self):
        outside = self.base / "elsewhere"
        for number in range(8):
            self.claude_file(self.root, f"{number}1111111-1111-4111-8111-111111111111", records=[self.typed(self.root)])
            self.codex_file(outside, f"{number}2222222-2222-4222-8222-222222222222", records=[
                {"type": "session_meta", "payload": {"cwd": str(outside)}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": "Hello"}}])
        with mock.patch.object(found_module, "within", side_effect=within) as placed:
            self.assertEqual(len(self.finder.scan()), 8)
        self.assertEqual(sorted(call.args[0] for call in placed.call_args_list), sorted([str(self.root), str(outside)]))

    def test_a_subagent_folder_and_a_not_jsonl_file_are_never_conversations(self):
        folder = self.claude / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.root))
        subagents = folder / "55555555-5555-4555-8555-555555555555"
        subagents.mkdir(parents=True)
        (subagents / "agent-1.jsonl").write_text(json.dumps(self.typed(self.root)) + "\n", encoding="utf-8")
        (folder / "notes.txt").write_text(json.dumps(self.typed(self.root)) + "\n", encoding="utf-8")
        self.assertEqual(self.finder.scan(), [])

    def test_the_last_title_record_in_the_file_counts(self):
        self.claude_file(self.root, "66666666-6666-4666-8666-666666666666",
                         records=[{"type": "agent-name", "agentName": "First"},
                                  self.typed(self.root),
                                  {"type": "custom-title", "customTitle": "The owner's"},
                                  self.assistant(self.root),
                                  {"type": "agent-name", "agentName": "The last one"}])
        (item,) = self.finder.scan()
        self.assertEqual(item.title, "The last one")

    def test_the_first_message_is_the_first_line_a_person_typed_at_most_120_characters(self):
        self.claude_file(self.root, "67676767-6767-4676-8676-676767676767",
                         records=[{"type": "user", "cwd": str(self.root), "isMeta": True,
                                   "message": {"role": "user", "content": "meta"}},
                                  self.typed(self.root, "x" * 400 + "\nsecond line")])
        (item,) = self.finder.scan()
        self.assertEqual(len(item.first_message), found_module.FIRST_MESSAGE_CHARS)
        self.assertFalse(item.first_message.endswith("\n"))

    def test_an_unchanged_file_is_not_read_again(self):
        padding = "\n".join("line %d of a long working note" % step for step in range(20))
        records = [self.typed(self.root)] + [self.assistant(self.root) for _ in range(5)]
        records += [{"type": "assistant", "cwd": str(self.root), "timestamp": "2026-12-15T10:00:05.000Z",
                     "message": {"role": "assistant", "model": "claude-sonnet-5",
                                 "content": [{"type": "text", "text": padding}]}} for _ in range(400)]
        path = self.claude_file(self.root, "77777777-7777-4777-8777-777777777777", records=records)
        self.assertGreater(path.stat().st_size, found_module.HEAD_STEP)
        reads = []
        real = found_module._read_bytes

        def counted(name, start, length):
            reads.append((Path(name).name, start, length))
            return real(name, start, length)

        with mock.patch.object(found_module, "_read_bytes", counted):
            self.assertEqual(len(self.finder.scan()), 1)
            first = len(reads)
            self.assertEqual(len(self.finder.scan()), 1)
        self.assertGreater(first, 1, "the head grew to reach the first message and the tail was read")
        self.assertEqual(len(reads), first, "an unchanged file is not read again")

    def test_a_conversation_scanned_before_its_first_message_is_found_once_it_has_one(self):
        claude = self.claude_file(self.root, "78787878-7878-4787-8787-787878787878",
                                  records=[{"type": "attachment", "cwd": str(self.root)}])
        codex = self.codex_file(self.root, "0199c0de-8888-7000-8000-000000000000", records=[
            {"type": "session_meta", "payload": {"cwd": str(self.root)}}])
        self.assertEqual(self.finder.scan(), [])
        _append(claude, self.typed(self.root, "Plan the quarter"))
        _append(codex, {"type": "event_msg", "payload": {"type": "user_message", "message": "Build the plan"}})
        self.assertEqual({item.client: item.first_message for item in self.finder.scan()},
                         {"claude": "Plan the quarter", "codex": "Build the plan"})

    def test_a_head_searched_in_full_is_not_read_again_when_the_file_grows(self):
        path = self.claude_file(self.root, "79797979-7979-4797-8797-797979797979",
                                records=[self.assistant(self.root) for _ in range(20)])
        reads = []
        real = found_module._read_bytes

        def counted(name, start, length):
            reads.append(start)
            return real(name, start, length)

        with mock.patch.object(found_module, "HEAD_LIMIT", 1024), mock.patch.object(found_module, "TAIL_BYTES", 256), \
                mock.patch.object(found_module, "_read_bytes", counted):
            self.assertGreater(path.stat().st_size, found_module.HEAD_LIMIT)
            self.assertEqual(self.finder.scan(), [])
            self.assertEqual(reads.count(0), 1, "the head was searched")
            _append(path, self.typed(self.root, "Far behind the window"))
            self.assertEqual(self.finder.scan(), [])
        self.assertEqual(reads.count(0), 1, "a head without a message is not searched for ever")
        self.assertEqual(len(reads), 3, "only the tail was read of the grown file")

    # -- Codex

    def test_a_codex_rollout_is_found_from_its_session_meta_and_a_person_message(self):
        self.codex_file(self.root, "0199c0de-0000-7000-8000-000000000000", records=[
            {"timestamp": "2026-12-15T10:00:00.000Z", "type": "session_meta", "payload": {"cwd": str(self.root)}},
            {"timestamp": "2026-12-15T10:00:01.000Z", "type": "turn_context", "payload": {"cwd": str(self.root), "model": "gpt-6"}},
            {"timestamp": "2026-12-15T10:00:02.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Build the plan"}]}},
            {"timestamp": "2026-12-15T10:00:03.000Z", "type": "event_msg", "payload": {"type": "task_started"}}])
        (item,) = self.finder.scan()
        self.assertEqual((item.client, item.conversation_id, item.cwd, item.first_message, item.model),
                         ("codex", "0199c0de-0000-7000-8000-000000000000", str(self.root), "Build the plan", "gpt-6"))
        self.assertEqual(item.last_active_at, "2026-12-15T10:00:03.000Z")

    def test_codex_project_instructions_and_a_pasted_block_do_not_name_a_conversation(self):
        self.codex_file(self.root, "0199c0de-7777-7000-8000-000000000000", records=[
            {"type": "session_meta", "payload": {"cwd": str(self.root)}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text",
                                                               "text": "# AGENTS.md instructions for /work\n\n<INSTRUCTIONS>be good</INSTRUCTIONS>"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": "Build the plan"}]}}])
        self.claude_file(self.root, "67676767-0000-4676-8676-000000000000",
                         records=[self.typed(self.root, '<pasted_content id="12">\n  Plan the launch  \n</pasted_content>')])
        found = {item.conversation_id: item.first_message for item in self.finder.scan()}
        self.assertEqual(found, {"0199c0de-7777-7000-8000-000000000000": "Build the plan",
                                 "67676767-0000-4676-8676-000000000000": "Plan the launch"})

    def test_codex_injected_context_is_not_a_typed_message_and_old_or_compressed_files_are_skipped(self):
        self.codex_file(self.root, "0199c0de-1111-7000-8000-000000000000", records=[
            {"type": "session_meta", "payload": {"cwd": str(self.root)}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": "<environment_context>cwd</environment_context>"}]}}])
        self.codex_file(self.root, "0199c0de-2222-7000-8000-000000000000", day=_day(200), records=[
            {"type": "session_meta", "payload": {"cwd": str(self.root)}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": "Old one"}]}}])
        compressed = self.codex_file(self.root, "0199c0de-3333-7000-8000-000000000000")
        compressed.write_bytes(b"\x28\xb5\x2f\xfd compressed bytes")
        self.assertEqual(self.finder.scan(), [])

    @unittest.skipIf(sys.platform == "darwin", "macOS shows no descriptor table, so no holder is found there")
    def test_only_a_codex_client_writing_the_rollout_holds_a_codex_conversation(self):
        path = self.codex_file(self.root, "0199c0de-5555-7000-8000-000000000000", records=[
            {"type": "session_meta", "payload": {"cwd": str(self.root)}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": "Go"}]}}])
        (item,) = self.finder.scan()
        # This process has the file open for writing: it is never the client that holds the conversation.
        with open(path, "a", encoding="utf-8"):
            self.assertIsNone(self.finder.elsewhere(item, fresh=True))
        # A process that is not the Codex client holds the file too (an editor, a backup): never the conversation's client.
        self.holder(path, argv0="editor")
        self.assertIsNone(self.finder.elsewhere(item, fresh=True))
        # The Codex client reading the file holds nothing: only the client writing it does.
        self.holder(path, argv0="codex", writing=False)
        self.assertIsNone(self.finder.elsewhere(item, fresh=True))
        writer = self.holder(path, argv0="codex")
        held = self.finder.elsewhere(item, fresh=True)
        self.assertEqual((held["app"], held["pid"], held["multi"]), ("terminal", writer.pid, False))
        self.assertEqual(held["started"], str(found_module.layout.process_ticks(
            found_module.layout.process_identity(writer.pid))))
        # One Codex program with another conversation's rollout open for writing serves both: it is never signalled.
        _stop(writer)
        other = self.codex_file(self.root, "0199c0de-6666-7000-8000-000000000000", records=[
            {"type": "session_meta", "payload": {"cwd": str(self.root)}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": "Both"}]}}])
        both = self.holder(path, argv0="codex", extra=other)
        held = self.finder.elsewhere(item, fresh=True)
        self.assertEqual(held["pid"], both.pid)
        self.assertTrue(held["multi"], "a program serving several conversations is not signalled")

    def holder(self, path, *, argv0, writing=True, extra=None):
        """A real child this test starts and stops: it opens ``path`` (and ``extra``) and sleeps.

        ``argv0`` is the process's own program name, as a client sets it: ``codex`` makes it a Codex client for the code
        that looks for one, ``editor`` does not."""
        kind = ">>" if writing else "<"
        script = 'exec 3%s"$1"; exec 4%s"$2"; while :; do sleep 1; done' % (kind, kind)
        process = subprocess.Popen([argv0, "-c", script, "sh", str(path), str(extra or path)], executable="/bin/sh")
        self.addCleanup(_stop, process)
        self.assertTrue(_wait_for(lambda: _opens(process.pid, path)),
                        "the child did not open the rollout file")
        return process

    def test_a_codex_conversation_whose_turn_has_not_ended_is_busy(self):
        path = self.codex_file(self.root, "0199c0de-4444-7000-8000-000000000000", records=[
            {"type": "session_meta", "payload": {"cwd": str(self.root)}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": "Go"}]}},
            {"type": "event_msg", "payload": {"type": "task_started"}}])
        (item,) = self.finder.scan()
        self.assertTrue(self.finder._codex_busy(item.path))
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete"}}) + "\n")
        self.assertFalse(self.finder._codex_busy(item.path))

    # -- what holds a conversation now

    def test_a_running_claude_client_is_the_one_that_holds_the_conversation(self):
        conversation = found_module.Conversation(
            client="claude", conversation_id="88888888-8888-4888-8888-888888888888", home=str(self.claude),
            default_home=True, path=str(self.root / "conversation.jsonl"), cwd=str(self.root), title="",
            first_message="Hello", last_active_at=None, model=None)
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(_stop, child)
        folder = self.claude / "sessions"
        folder.mkdir(parents=True)
        record = {"pid": child.pid, "sessionId": conversation.conversation_id, "cwd": str(self.root),
                  "procStart": int(found_module.layout.process_ticks(found_module.layout.process_identity(child.pid))),
                  "name": "Quarter", "nameSource": "user", "entrypoint": "claude-desktop", "status": "busy"}
        (folder / f"{child.pid}.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(self.finder.elsewhere(conversation),
                         {"app": "claude-app", "busy": True, "pid": child.pid, "started": str(record["procStart"])})
        record.update(status="idle", entrypoint="cli")
        (folder / f"{child.pid}.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(self.finder.elsewhere(conversation)["app"], "terminal")
        self.assertFalse(self.finder.elsewhere(conversation)["busy"])
        # A finished turn with a background command left keeps the record at ``shell`` for days: it is not busy either.
        record.update(status="shell")
        (folder / f"{child.pid}.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertFalse(self.finder.elsewhere(conversation)["busy"])
        record.update(status="working")
        # A reused pid (another start time) is not that client.
        record["procStart"] = str(record["procStart"] + 1)
        (folder / f"{child.pid}.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertIsNone(self.finder.elsewhere(conversation))
        # A client of a Qorqbot host is never elsewhere.
        record["procStart"] = str(int(record["procStart"]) - 1)
        (folder / f"{child.pid}.json").write_text(json.dumps(record), encoding="utf-8")
        with mock.patch.object(found_module, "_host_client", return_value=True):
            self.assertIsNone(self.finder.elsewhere(conversation))

    def test_elsewhere_of_a_conversation_nobody_holds_is_none(self):
        conversation = {"client": "claude", "conversation_id": "nobody", "home": str(self.claude), "path": str(self.root)}
        self.assertIsNone(self.finder.elsewhere(conversation))
        self.assertIsNone(self.finder.elsewhere({"client": "codex", "conversation_id": "x", "path": "/nonexistent"}))
        self.assertIsNone(self.finder.elsewhere({"client": "other"}))

    # -- the homes

    def test_homes_are_read_once_and_a_home_that_is_gone_is_skipped(self):
        (self.claude / "projects").mkdir()
        self.homes = [Home("claude", str(self.claude), True), Home("claude", str(self.claude), True),
                      Home("claude", str(self.base / "missing"), False), Home("codex", str(self.codex), False)]
        found = self.finder.homes()
        self.assertEqual([(home.client, home.path) for home in found],
                         [("claude", str(self.claude)), ("codex", str(self.codex))])

    def test_default_homes_use_the_owner_home_its_configured_home_and_the_siblings_with_projects(self):
        home = self.base / "owner"
        (home / ".claude" / "projects").mkdir(parents=True)
        (home / ".claude-b" / "projects").mkdir(parents=True)
        (home / ".claude-c").mkdir()
        configured = self.base / "service-claude"
        configured.mkdir()
        environment = {"HOME": "/not/the/owner", "QORQUT_NATIVE_USER_ENV": json.dumps({"HOME": str(home)}),
                       "CLAUDE_CONFIG_DIR": str(configured), "CODEX_HOME": str(self.base / "service-codex")}
        homes = default_homes(environment)
        self.assertEqual([(item.client, item.path, item.default_home) for item in homes], [
            ("claude", str(configured), False),
            ("claude", str(home / ".claude"), True),
            ("claude", str(home / ".claude-b"), False),
            ("codex", str(self.base / "service-codex"), False),
            ("codex", str(home / ".codex"), True)])
        # A service configured with the owner's own home is still that home's client: it must be started without the
        # variable, so the configured home is the default one, not a second home beside it.
        (home / ".codex").mkdir()
        own = {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude"),
               "CODEX_HOME": str(home / ".codex")}
        own_finder = FoundConversations(self.root, homes=lambda: default_homes(own))
        self.assertEqual([(item.client, item.path, item.default_home) for item in own_finder.homes()], [
            ("claude", str(home / ".claude"), True),
            ("claude", str(home / ".claude-b"), False),
            ("codex", str(home / ".codex"), True)],
            "the configured home is the owner's own, named once with its default flag")

    # -- the root, however it is named

    def test_a_second_name_for_the_root_matches_by_the_files_itself(self):
        link = self.base / "mounted-operations"
        try:
            os.symlink(self.operations, link)
        except (OSError, NotImplementedError):
            self.skipTest("this system has no symbolic links")
        self.assertEqual(relative_parts(link / "expert-agents" / "work" / CLASS / SESSION, self.root),
                         ("work", CLASS, SESSION))
        self.assertTrue(within(link / "expert-agents", self.root))
        self.assertFalse(within(self.base / "elsewhere", self.root))


def _append(path, record):
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")


def _opens(pid, path):
    """Whether this process has the file open now, read from its own descriptor table."""
    try:
        from qorqut_system import processes
        links = processes.open_links(int(pid))
    except Exception:  # noqa: BLE001 - a process that cannot be read has no links
        return False
    target = os.path.realpath(str(path))
    return any(os.path.realpath(link) == target for link in links)


def _wait_for(condition, seconds=5.0):
    until = time.time() + seconds
    while time.time() < until:
        if condition():
            return True
        time.sleep(0.02)
    return False


def _stop(process):
    process.terminate()
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:  # pragma: no cover - a child that will not go
        process.kill()
        process.wait(5)


if __name__ == "__main__":
    unittest.main()