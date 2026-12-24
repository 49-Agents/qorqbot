"""An expert session's history: the agent chat's projection over the client's own transcript file.

One file per client, the way each one writes it; pages cut at record boundaries; the host's own record says where the
file is. Nothing here starts a client or touches an installation."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from qorqut.expert_agents import history
from qorqut.managed_runtime import state as layout

CONVERSATION = "b0c1d2e3-4f50-4617-8a9b-0c1d2e3f4a5b"
CODEX_CONVERSATION = "019ad0c1-2d3e-7f40-8a51-6b7c8d9e0f11"
# The host state folder is named by the session row's internal uuid, never by the id the owner sees.
SESSION_UUID = "11111111-1111-4111-8111-111111111111"


def claude(kind, uuid, text=None, *, stop=None, session=CONVERSATION, timestamp="2026-12-08T10:00:00.000Z"):
    content = [{"type": "text", "text": text}] if text is not None else []
    return {"type": kind, "uuid": uuid, "sessionId": session, "timestamp": timestamp,
            "message": {"role": kind, "content": content, "model": "claude-test", "stop_reason": stop}}


def codex(kind, payload, timestamp="2026-12-08T10:00:00.000Z"):
    return {"type": kind, "timestamp": timestamp, "payload": payload}


CLAUDE_TURNS = [
    claude("user", "u1", "Plan the quarter"),
    claude("assistant", "a1", "Reading the projects", stop=None),
    claude("assistant", "a2", "Here is the plan.", stop="end_turn"),
]

CODEX_TURNS = [
    codex("session_meta", {"type": "session_meta", "id": CODEX_CONVERSATION}),
    codex("event_msg", {"type": "task_started"}),
    codex("event_msg", {"type": "user_message", "message": "Plan the quarter"}),
    codex("response_item", {"type": "message", "role": "assistant", "id": "m1",
                            "content": [{"type": "output_text", "text": "Here is the plan."}], "phase": "final_answer"}),
    codex("event_msg", {"type": "task_complete"}),
]


def write(records, folder) -> Path:
    path = Path(folder) / "transcript.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


class HistoryTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folder = holder.name

    def read(self, client, conversation, records, **options):
        path = write(records, self.folder)
        found = history.read(client, conversation, path, **options)
        return found["entries"], found["older"]

    # ----- each client's own file ------------------------------------------------------------------------------------

    def test_a_claude_transcript_yields_the_owner_and_the_agent_turns_in_order(self):
        entries, older = self.read("claude", CONVERSATION, CLAUDE_TURNS)
        self.assertIsNone(older)
        self.assertEqual([(entry["speaker"], entry["text"]) for entry in entries],
                         [("user", "Plan the quarter"), ("agent", "Reading the projects"), ("agent", "Here is the plan.")])
        # A mid-work line says it is partial; the record that ended the turn is the complete reply.
        self.assertEqual([entry["partial"] for entry in entries], [None, True, False])
        self.assertEqual(entries[0]["timestamp"], "2026-12-08T10:00:00.000Z")
        self.assertEqual(entries[0]["identity"], "native_id")
        self.assertEqual(entries[0]["position"], 0)

    def test_a_codex_transcript_yields_the_same_conversation(self):
        entries, older = self.read("codex", CODEX_CONVERSATION, CODEX_TURNS)
        self.assertIsNone(older)
        self.assertEqual([(entry["speaker"], entry["text"]) for entry in entries],
                         [("user", "Plan the quarter"), ("agent", "Here is the plan.")])
        # Codex writes the phase on the record; a reply it names only at the turn's end is complete all the same.
        self.assertEqual([entry["partial"] for entry in entries], [None, False])

    def test_a_codex_reply_named_only_at_the_turn_end_is_shown(self):
        records = [codex("session_meta", {"type": "session_meta", "id": CODEX_CONVERSATION}),
                   codex("event_msg", {"type": "task_started"}),
                   codex("event_msg", {"type": "user_message", "message": "Plan the quarter"}),
                   codex("event_msg", {"type": "task_complete", "last_agent_message": "Here is the plan."})]
        entries, _ = self.read("codex", CODEX_CONVERSATION, records)
        self.assertEqual([(entry["speaker"], entry["text"], entry["partial"]) for entry in entries],
                         [("user", "Plan the quarter", None), ("agent", "Here is the plan.", False)])

    def test_another_conversation_in_the_same_file_is_not_shown(self):
        records = [claude("user", "u1", "Not ours", session="another-conversation"), *CLAUDE_TURNS]
        entries, _ = self.read("claude", CONVERSATION, records)
        self.assertEqual([entry["text"] for entry in entries],
                         ["Plan the quarter", "Reading the projects", "Here is the plan."])

    def test_the_entry_keys_are_stable_and_distinct(self):
        path = write(CLAUDE_TURNS, self.folder)
        first = history.read("claude", CONVERSATION, path)["entries"]
        second = history.read("claude", CONVERSATION, path)["entries"]
        self.assertEqual([entry["key"] for entry in first], [entry["key"] for entry in second])
        self.assertEqual(len({entry["key"] for entry in first}), len(first))

    # ----- pages -----------------------------------------------------------------------------------------------------

    def test_pages_are_cut_at_record_boundaries_and_walk_back_to_the_start(self):
        records = []
        for index in range(6):
            records += [claude("user", f"u{index}", f"message {index}"),
                        claude("assistant", f"a{index}", f"reply {index}", stop="end_turn")]
        path = write(records, self.folder)
        newest = history.read("claude", CONVERSATION, path, limit=2)
        self.assertEqual([entry["text"] for entry in newest["entries"]], ["message 5", "reply 5"])
        self.assertIsNotNone(newest["older"])
        older = history.read("claude", CONVERSATION, path, before=newest["older"], limit=2)
        self.assertEqual([entry["text"] for entry in older["entries"]], ["message 4", "reply 4"])
        everything, cursor = [], newest["older"]
        while cursor is not None:
            page = history.read("claude", CONVERSATION, path, before=cursor, limit=3)
            everything = [entry["text"] for entry in page["entries"]] + everything
            cursor = page["older"]
        self.assertEqual(everything, [f"{word} {index}" for index in range(5) for word in ("message", "reply")])

    def test_a_window_that_starts_in_the_middle_of_a_conversation_still_projects(self):
        second = [codex("event_msg", {"type": "task_started"}),
                  codex("event_msg", {"type": "user_message", "message": "And the risks"}),
                  codex("response_item", {"type": "message", "role": "assistant", "id": "m2",
                                          "content": [{"type": "output_text", "text": "Here are the risks."}],
                                          "phase": "final_answer"}),
                  codex("event_msg", {"type": "task_complete"})]
        path = Path(self.folder) / "transcript.jsonl"
        first = "".join(json.dumps(record) + "\n" for record in CODEX_TURNS)
        path.write_text(first + "".join(json.dumps(record) + "\n" for record in second))
        # The second turn begins here, behind it only its own records: no ``session_meta`` line is in the window.
        begin = len(first.encode())
        entries, completed = history._project(path, "codex", CODEX_CONVERSATION, begin, path.stat().st_size)
        self.assertEqual([(entry.speaker, entry.text) for entry in entries],
                         [("user", "And the risks"), ("agent", "Here are the risks.")])
        self.assertEqual({entry.offset for entry in entries if entry.partial is False} - completed, set())
        self.assertTrue(completed)

    def test_the_cursor_zero_has_nothing_before_it(self):
        path = write(CLAUDE_TURNS, self.folder)
        self.assertEqual(history.read("claude", CONVERSATION, path, before=0), {"entries": [], "older": None})

    # ----- facts that are simply absent ------------------------------------------------------------------------------

    def test_a_file_that_is_not_there_yet_is_an_empty_page(self):
        self.assertEqual(history.read("claude", CONVERSATION, Path(self.folder) / "nothing.jsonl"),
                         {"entries": [], "older": None})

    def test_an_unfinished_last_line_is_not_an_entry(self):
        path = write(CLAUDE_TURNS, self.folder)
        with open(path, "ab") as stream:
            stream.write(b'{"type": "user", "uuid": "u9", "sessionId": "' + CONVERSATION.encode() + b'"')
        entries = history.read("claude", CONVERSATION, path)["entries"]
        self.assertEqual([entry["text"] for entry in entries],
                         ["Plan the quarter", "Reading the projects", "Here is the plan."])

    def test_a_conversation_id_that_is_not_known_is_an_empty_page(self):
        path = write(CLAUDE_TURNS, self.folder)
        self.assertEqual(history.read("claude", None, path), {"entries": [], "older": None})
        self.assertEqual(history.read("other", CONVERSATION, path), {"entries": [], "older": None})

    # ----- where the file is -----------------------------------------------------------------------------------------

    def test_the_hosts_own_record_names_the_transcript(self):
        transcript = write(CLAUDE_TURNS, self.folder)
        root = Path(self.folder) / ".runtime" / "expert-agents"
        folder = root / SESSION_UUID
        folder.mkdir(parents=True)
        layout.write_json_private(folder / "host.json", {"schema_version": 1, "state": "ready", "client": "claude",
                                                        "session_id": CONVERSATION, "transcript_path": str(transcript)})
        self.assertEqual(history.location(root, SESSION_UUID),
                         {"client": "claude", "conversation_id": CONVERSATION, "path": str(transcript)})

    def test_no_host_record_is_no_transcript(self):
        root = Path(self.folder) / ".runtime" / "expert-agents"
        self.assertEqual(history.location(root, SESSION_UUID),
                         {"client": None, "conversation_id": None, "path": None})
        folder = root / SESSION_UUID
        folder.mkdir(parents=True)
        (folder / "host.json").write_text('{"client": "claude"}')
        os.chmod(folder / "host.json", 0o644)          # not private: the host's record is not trusted
        self.assertEqual(history.location(root, SESSION_UUID),
                         {"client": None, "conversation_id": None, "path": None})


if __name__ == "__main__":
    unittest.main()