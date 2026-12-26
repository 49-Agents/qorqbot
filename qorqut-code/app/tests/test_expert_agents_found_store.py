"""The found conversations as rows of the session store (``expert_agents/store.py``), on a temporary instance root.

No service, client, database or network is touched: a conversation is a small transcript file written by the test, and the
store's own files are read back as they are written."""
import errno
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from qorqut.expert_agents import found as found_module
from qorqut.expert_agents import store as store_module
from qorqut.expert_agents.store import SessionStore, is_found
from qorqut_operations.contracts import DomainError

CLASS = "business-planner"
CONVERSATION = "11111111-1111-4111-8111-111111111111"
OTHER_CONVERSATION = "22222222-2222-4222-8222-222222222222"
CODEX_CONVERSATION = "0199c0de-0000-7000-8000-000000000000"
ID_PATTERN = r"^[23456789abcdefghjkmnpqrstuvwxyz]{6}$"


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="expert-found-store-")
        self.addCleanup(directory.cleanup)
        self.instance = Path(directory.name)
        self.operations = self.instance / "operations"
        self.root = self.operations / "expert-agents"
        self.store = SessionStore(self.root)
        self.root.mkdir(parents=True)
        self.folder = self.root

    # -- what the clients would have written

    def transcript(self, cwd=None, conversation=CONVERSATION, title="Quarter plan"):
        folder = Path(cwd or self.root)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (conversation + ".jsonl")
        path.write_text(json.dumps({"type": "user", "cwd": str(cwd or self.root)}) + "\n", encoding="utf-8")
        return path

    def conversation(self, cwd=None, conversation=CONVERSATION, title="Quarter plan", client="claude", model=None):
        path = self.transcript(cwd, conversation)
        return found_module.Conversation(
            client=client, conversation_id=conversation, home=str(self.instance / "claude"), default_home=True,
            path=str(path), cwd=str(cwd or self.root), title=title, first_message="Plan the quarter",
            last_active_at="2026-12-15T10:00:00.000Z", model=model)

    def work_folder(self, session=CLASS + "/abc234"):
        return self.root / "work" / session

    def found_document(self):
        return json.loads((self.root / "found.json").read_text(encoding="utf-8"))

    def found_rows(self):
        return self.found_document()["conversations"]

    def index_bytes(self):
        return (self.root / "index.json").read_bytes()

    def load_class(self, class_id=CLASS):
        folder = self.root / "loaded-classes" / class_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "class.yaml").write_text("id: " + class_id + "\n", encoding="utf-8")

    def host_record(self, row, session_id):
        """The runtime's own record of an open session, named by the row's internal identity."""
        folder = self.operations / ".runtime" / "expert-agents" / row["uuid"]
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "host.json"
        path.write_text(json.dumps({"schema_version": 1, "state": "ready", "client": "claude",
                                    "session_id": session_id}), encoding="utf-8")
        path.chmod(0o600)
        return path

    # -- the row a conversation becomes

    def test_a_conversation_becomes_a_row_in_the_main_folder_and_one_in_a_class_folder(self):
        added = self.store.adopt([self.conversation(),
                                  self.conversation(cwd=self.work_folder(), conversation=OTHER_CONVERSATION,
                                                    title="Notes")])
        self.assertEqual(added, 2)
        self.assertEqual(stat.S_IMODE((self.root / "found.json").stat().st_mode), 0o600)
        rows = self.found_rows()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(set(row), set(store_module.FOUND_FIELDS))
            self.assertRegex(row["id"], ID_PATTERN)
            self.assertEqual((row["client"], row["name"], row["state"], row["archived"]),
                             ("claude", "", "open", False))
            self.assertIn(row["conversation_id"], (CONVERSATION, OTHER_CONVERSATION))
            self.assertEqual((row["model"], row["effort"], row["last_reply_at"], row["seen_at"]), (None, None, None, None))
            self.assertTrue(row["created_at"].endswith("Z"))
        main = next(row for row in rows if row["cwd"] == str(self.root))
        in_class = next(row for row in rows if row["cwd"] != str(self.root))
        self.assertEqual((main["class"], main["group"], main["title"], main["first_message"]),
                         (None, None, "Quarter plan", "Plan the quarter"))
        self.assertEqual((in_class["class"], in_class["group"], in_class["title"]), (CLASS, None, "Notes"))
        self.assertTrue(is_found(main))
        # Every existing route works on it: the row is one of the store's, its folder is its own.
        self.assertEqual(self.store.get(main["id"]), main)
        self.assertEqual(self.store.work_folder(in_class["id"]), self.work_folder())
        self.assertEqual(self.store.work_folder(main["id"]), self.root)
        ordered = sorted(rows, key=lambda item: (item["updated_at"], item["created_at"], item["id"]), reverse=True)
        self.assertEqual([item["id"] for item in self.store.list()], [item["id"] for item in ordered])

    def test_a_codex_conversation_becomes_a_row_with_its_own_client(self):
        self.store.adopt([self.conversation(conversation=CODEX_CONVERSATION, client="codex", model="gpt-6",
                                            title="")])
        (row,) = self.found_rows()
        # The model and effort of a found row are the owner's choice; the transcript's own model is read at the open.
        self.assertEqual((row["client"], row["conversation_id"], row["title"], row["model"], row["effort"]),
                         ("codex", CODEX_CONVERSATION, "", None, None))

    def test_an_unchanged_conversation_writes_nothing_and_a_changed_one_is_refreshed(self):
        self.store.adopt([self.conversation()])
        before = (self.root / "found.json").read_bytes()
        self.assertEqual(self.store.adopt([self.conversation()]), 0)
        self.assertEqual((self.root / "found.json").read_bytes(), before)
        self.assertEqual(self.store.adopt([self.conversation(title="A later title", model="claude-opus-5")]), 0)
        (row,) = self.found_rows()
        # The title is the file's; the model and effort of the row are the owner's and are left alone.
        self.assertEqual((row["title"], row["model"], row["cwd"]), ("A later title", None, str(self.root)))

    def test_an_unchanged_scan_looks_once_for_the_class_of_a_folder_many_conversations_share(self):
        items = [self.conversation(conversation=f"{number}{CONVERSATION[1:]}") for number in range(5)]
        self.assertEqual(self.store.adopt(items), 5)
        with mock.patch.object(found_module, "work_class", side_effect=found_module.work_class) as placed:
            self.assertEqual(self.store.adopt(items), 0)
        self.assertEqual(placed.call_count, 1)

    def test_a_conversation_whose_file_is_gone_leaves_the_list_and_stays_in_the_file(self):
        self.store.adopt([self.conversation()])
        (row,) = self.found_rows()
        Path(row["path"]).unlink()
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.store.get(row["id"])["id"], row["id"])
        self.assertEqual(len(self.found_rows()), 1)

    # -- never a duplicate

    def test_an_own_session_whose_id_is_only_in_its_host_record_is_not_adopted(self):
        own = self.store.create(CLASS, "claude")
        self.assertIsNone(own["conversation_id"])
        self.host_record(own, CONVERSATION)
        self.assertEqual(self.store.adopt([self.conversation()]), 0)
        self.assertFalse((self.root / "found.json").exists())

    def test_an_own_sessions_conversation_is_not_adopted_again(self):
        own = self.store.create(CLASS, "claude")
        self.store.set_conversation(own["id"], "claude", CONVERSATION)
        self.assertEqual(self.store.adopt([self.conversation()]), 0)
        self.assertFalse((self.root / "found.json").exists())

    def test_an_archived_found_session_does_not_come_back(self):
        self.store.adopt([self.conversation()])
        (row,) = self.found_rows()
        self.store.archive(row["id"])
        self.assertEqual(self.store.adopt([self.conversation()]), 0)
        self.assertEqual(self.store.list(), [])
        self.assertEqual([item["id"] for item in self.store.list(include_archived=True)], [row["id"]])
        self.assertEqual(len(self.found_rows()), 1)

    # -- the two files stay apart

    def test_index_json_is_byte_identical_when_found_rows_are_adopted_renamed_and_moved(self):
        self.load_class()
        own = self.store.create(CLASS, "claude")
        before = self.index_bytes()
        self.store.adopt([self.conversation(),
                          self.conversation(cwd=self.work_folder(), conversation=OTHER_CONVERSATION, title="Notes")])
        rows = self.found_rows()
        main = next(row for row in rows if row["class"] is None)
        in_class = next(row for row in rows if row["class"] is not None)
        self.store.rename(main["id"], "The owner's name")
        self.store.set_state(main["id"], "done")
        self.store.set_group(main["id"], CLASS)
        self.store.set_options(main["id"], {"model": "claude-opus-5", "effort": "high"})
        self.store.mark_reply(main["id"], "2026-12-15T11:00:00.000Z")
        self.store.mark_seen(main["id"], "2026-12-15T11:00:00.000Z")
        self.store.archive(in_class["id"])
        self.assertEqual(self.index_bytes(), before)
        found = self.store.get(main["id"])
        self.assertEqual((found["name"], found["state"], found["group"], found["model"], found["effort"]),
                         ("The owner's name", "done", CLASS, "claude-opus-5", "high"))
        self.assertTrue(self.store.get(in_class["id"])["archived"])
        self.assertEqual(own["name"], "", "the own row is untouched")

    def test_a_damaged_found_file_still_lists_the_own_rows(self):
        own = self.store.create(CLASS, "claude")
        for damaged in ("{", "[]", '{"schema_version": 2, "conversations": []}',
                        '{"schema_version": 1, "conversations": [{"id": "../../etc"}]}'):
            (self.root / "found.json").write_text(damaged, encoding="utf-8")
            store = SessionStore(self.root)
            # One line in the log per store, never one per poll.
            with self.assertLogs(store_module.LOG, "WARNING") as lines:
                self.assertEqual([row["id"] for row in store.list()], [own["id"]])
                self.assertEqual(store.get(own["id"])["id"], own["id"])
            self.assertEqual(len(lines.records), 1)
            # A write never replaces the index it reads.
            self.assertEqual(store.rename(own["id"], "Kept")["name"], "Kept")

    def test_a_found_file_that_could_not_be_read_once_keeps_every_row(self):
        self.store.adopt([self.conversation()])
        (row,) = self.found_rows()
        self.store.rename(row["id"], "Mine")
        self.store.set_state(row["id"], "done")
        self.store.archive(row["id"])
        before = (self.root / "found.json").read_bytes()
        real = Path.read_bytes

        def failing(path):
            if path.name == "found.json":
                raise OSError(errno.EMFILE, "Too many open files")
            return real(path)

        with mock.patch.object(Path, "read_bytes", failing):
            with self.assertRaises(DomainError) as raised:
                self.store.adopt([self.conversation(), self.conversation(conversation=OTHER_CONVERSATION)])
            self.assertEqual(raised.exception.code, "operation_failed")
        self.assertEqual((self.root / "found.json").read_bytes(), before)
        # The next tick reads the file again: the new conversation is taken in beside the row that was there.
        self.assertEqual(self.store.adopt([self.conversation(), self.conversation(conversation=OTHER_CONVERSATION)]), 1)
        kept = self.store.get(row["id"])
        self.assertEqual((kept["name"], kept["state"], kept["archived"]), ("Mine", "done", True))

    def test_no_change_is_written_over_a_damaged_found_file(self):
        self.load_class()
        self.store.adopt([self.conversation()])
        (row,) = self.found_rows()
        changes = (lambda: self.store.adopt([self.conversation()]), lambda: self.store.rename(row["id"], "Mine"),
                   lambda: self.store.mark_seen(row["id"], "2026-12-15T11:00:00.000Z"),
                   lambda: self.store.set_group(row["id"], CLASS))
        for damaged in ("{", json.dumps(self.found_document() | {"schema_version": 2})):
            (self.root / "found.json").write_text(damaged, encoding="utf-8")
            for change in changes:
                with self.assertRaises(DomainError) as raised:
                    change()
                self.assertEqual(raised.exception.code, "operation_failed")
                self.assertEqual((self.root / "found.json").read_text(encoding="utf-8"), damaged)
            # A new session needs only the ids of that file, so it is created all the same.
            self.assertEqual(self.store.create(CLASS, "claude")["class"], CLASS)

    # -- the class the owner moves a conversation to

    def test_only_a_found_conversation_in_no_class_folder_moves_and_only_to_a_loaded_class(self):
        self.load_class()
        own = self.store.create(CLASS, "claude")
        self.store.adopt([self.conversation(),
                          self.conversation(cwd=self.work_folder(), conversation=OTHER_CONVERSATION, title="Notes")])
        rows = self.found_rows()
        main = next(row for row in rows if row["class"] is None)
        in_class = next(row for row in rows if row["class"] is not None)
        self.assertEqual(self.store.set_group(main["id"], CLASS)["group"], CLASS)
        self.assertEqual(self.store.set_group(main["id"], None)["group"], None)
        for session_id in (in_class["id"], own["id"]):
            with self.assertRaises(DomainError) as raised:
                self.store.set_group(session_id, CLASS)
            self.assertEqual(raised.exception.code, "validation_error")
        with self.assertRaises(DomainError) as raised:
            self.store.set_group(main["id"], "not-loaded")
        self.assertEqual(raised.exception.code, "validation_error")
        with self.assertRaises(DomainError) as raised:
            self.store.set_group(main["id"], "Not A Class")
        self.assertEqual(raised.exception.code, "validation_error")

    # -- everything else works by id, on either kind

    def test_rename_state_and_archive_keep_the_owner_name_only(self):
        self.store.adopt([self.conversation()])
        (row,) = self.found_rows()
        self.assertEqual(self.store.rename(row["id"], "  Mine  ")["name"], "Mine")
        self.assertEqual(self.store.rename(row["id"], "   ")["name"], "")
        with self.assertRaises(DomainError) as raised:
            self.store.rename(row["id"], "two\nlines")
        self.assertEqual(raised.exception.code, "validation_error")

    def test_sync_session_file_does_nothing_for_a_found_conversation(self):
        self.store.adopt([self.conversation(cwd=self.work_folder())])
        (row,) = self.found_rows()
        session_file = self.work_folder() / "SESSION.md"
        session_file.write_text("---\nname: The model's name\nsummary: A summary\n---\n", encoding="utf-8")
        synced = self.store.sync_session_file(row["id"])
        self.assertEqual((synced["name"], synced["title"]), ("", "Quarter plan"))
        self.assertEqual(session_file.read_text(encoding="utf-8"),
                         "---\nname: The model's name\nsummary: A summary\n---\n")

    def test_an_id_is_drawn_against_both_files(self):
        with mock.patch.object(store_module.secrets, "choice", side_effect=["2"] * 6 + ["3"] * 6):
            own = self.store.create(CLASS, "claude")
        self.assertEqual(own["id"], "222222")
        with mock.patch.object(store_module.secrets, "choice", side_effect=["2"] * 6 + ["4"] * 6):
            self.store.adopt([self.conversation()])
        (row,) = self.found_rows()
        self.assertEqual(row["id"], "444444")

    def test_reading_creates_nothing_and_an_unknown_id_is_not_found(self):
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.store.own_rows(), [])
        with self.assertRaises(DomainError) as raised:
            self.store.get("222222")
        self.assertEqual(raised.exception.code, "not_found")
        self.assertFalse((self.root / "found.json").exists())

    def test_an_archived_found_conversation_is_still_read_and_its_folder_is_its_cwd(self):
        self.store.adopt([self.conversation(cwd=self.work_folder())])
        (row,) = self.found_rows()
        self.store.archive(row["id"])
        self.assertTrue(self.store.get(row["id"])["archived"])
        self.assertEqual(self.store.work_folder(row["id"]), self.work_folder())
        self.assertEqual(self.store.list(), [])
        self.assertEqual(len(self.store.own_rows(include_archived=True)), 0)


if __name__ == "__main__":
    unittest.main()