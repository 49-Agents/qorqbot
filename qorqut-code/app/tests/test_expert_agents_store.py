"""The expert agent session store on a temporary instance root: no service, client, database or network is touched."""
import itertools
import json
from pathlib import Path
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

from qorqut.expert_agents import store as store_module
from qorqut.expert_agents.http import _unread as unread
from qorqut.expert_agents.store import STATES, SessionStore
from qorqut_operations.contracts import DomainError
from qorqut_agentic.util import split_frontmatter

ID_PATTERN = r"^[23456789abcdefghjkmnpqrstuvwxyz]{6}$"


class StoreTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="expert-agents-store-")
        self.addCleanup(directory.cleanup)
        self.instance = Path(directory.name).resolve()
        self.root = self.instance / "expert-agents"
        self.store = SessionStore(self.root)
        self.clock = itertools.count(1)

    # helpers

    def index(self):
        return json.loads((self.root / "index.json").read_text(encoding="utf-8"))

    def session_file(self, row):
        return self.store.work_folder(row["id"]) / "SESSION.md"

    def write_session_file(self, row, text):
        path = self.session_file(row)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def fields(self, row):
        fields, problem = split_frontmatter(self.session_file(row).read_text(encoding="utf-8"))
        self.assertIsNone(problem)
        return fields

    def stamps(self):
        """Deterministic, increasing timestamps for the store, so an order is never a guess."""
        return mock.patch.object(store_module, "utc_now", side_effect=self.now)

    def now(self):
        return f"2026-12-08T00:00:{next(self.clock):02d}.000000Z"

    # the row, the folder and the session file

    def test_create_writes_the_row_the_folder_and_the_session_file(self):
        row = self.store.create("business-planner", "claude", name="Quarter plan", model="claude-sonnet-5",
                                effort="high")
        self.assertEqual(set(row), set(store_module.ROW_FIELDS))
        self.assertRegex(row["id"], ID_PATTERN)
        self.assertEqual((row["name"], row["name_by"]), ("Quarter plan", "owner"))
        self.assertEqual((row["summary"], row["state"], row["archived"]), ("", "open", False))
        self.assertEqual((row["provider"], row["model"], row["effort"]), ("claude", "claude-sonnet-5", "high"))
        self.assertEqual((row["conversation_id"], row["last_reply_at"], row["seen_at"]), (None, None, None))
        self.assertEqual(row["created_at"], row["updated_at"])
        self.assertTrue(row["created_at"].endswith("Z"))
        self.assertEqual(self.index(), {"schema_version": 1, "sessions": [row]})
        self.assertEqual(stat.S_IMODE((self.root / "index.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.session_file(row).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.store.work_folder(row["id"]).stat().st_mode), 0o700)
        self.assertEqual(self.store.work_folder(row["id"]), self.root / "work" / "business-planner" / row["id"])
        self.assertEqual(self.fields(row), {"name": "Quarter plan", "summary": ""})
        self.assertEqual(self.store.get(row["id"]), row)

    def test_an_unnamed_session_starts_empty(self):
        row = self.store.create("business-planner", "codex", name="   ")
        self.assertEqual((row["name"], row["name_by"]), ("", None))
        self.assertEqual((row["model"], row["effort"]), (None, None))
        self.assertEqual(self.fields(row), {"name": "", "summary": ""})

    def test_reading_creates_nothing(self):
        self.assertEqual(self.store.list(), [])
        with self.assertRaises(DomainError) as raised:
            self.store.get("222222")
        self.assertEqual(raised.exception.code, "not_found")
        self.assertFalse(self.root.exists())

    def test_a_session_is_found_by_its_id_only(self):
        row = self.store.create("business-planner", "claude")
        copy = self.store.get(row["id"])
        copy["name"] = "changed"
        self.assertEqual(self.store.get(row["id"])["name"], "")
        self.assertEqual(self.store.get(row["id"])["id"], row["id"])

    # ids

    def test_ids_are_well_formed_and_unique_against_every_row_archived_included(self):
        rows = [self.store.create("business-planner", "claude") for _ in range(20)]
        self.store.archive(rows[0]["id"])
        rows += [self.store.create("business-planner", "codex") for _ in range(10)]
        ids = [row["id"] for row in rows]
        self.assertEqual(len(ids), len(set(ids)))
        for session_id in ids:
            self.assertRegex(session_id, ID_PATTERN)
        self.assertEqual([stored["id"] for stored in self.index()["sessions"]], ids)

    def test_an_exhausted_id_pool_is_a_retryable_error(self):
        with mock.patch.object(store_module.secrets, "choice", return_value="2"):
            self.store.create("business-planner", "claude")
            with self.assertRaises(DomainError) as raised:
                self.store.create("business-planner", "claude")
        self.assertEqual((raised.exception.code, raised.exception.retryable), ("operation_unavailable", True))

    # the list and the state ball

    def test_list_orders_by_the_last_change_and_hides_the_archive(self):
        with self.stamps():
            first = self.store.create("business-planner", "claude")
            second = self.store.create("business-planner", "claude")
            third = self.store.create("business-planner", "claude")
        self.assertEqual([row["id"] for row in self.store.list()], [third["id"], second["id"], first["id"]])
        with self.stamps():
            self.store.set_state(first["id"], "working")
            archived = self.store.archive(second["id"])
        self.assertEqual([row["id"] for row in self.store.list()], [first["id"], third["id"]])
        self.assertTrue(archived["archived"])
        self.assertEqual([row["id"] for row in self.store.list(include_archived=True)],
                         [second["id"], first["id"], third["id"]])

    def test_set_state_takes_the_ball_values_and_writes_only_a_change(self):
        with self.stamps():
            row = self.store.create("business-planner", "claude")
        for state in STATES:
            self.assertEqual(self.store.set_state(row["id"], state)["state"], state)
        unchanged = self.store.set_state(row["id"], "cancelled")
        self.assertEqual(unchanged["updated_at"], self.store.get(row["id"])["updated_at"])
        for bad in ("thinking", "", None):
            with self.assertRaises(DomainError) as raised:
                self.store.set_state(row["id"], bad)
            self.assertEqual(raised.exception.code, "validation_error")

    # the unread rule

    def test_unread_follows_the_reply_and_the_owner_view(self):
        row = self.store.create("business-planner", "claude")
        self.assertFalse(unread(row))
        replied = self.store.mark_reply(row["id"], "2026-12-08T10:00:00.000000Z")
        self.assertTrue(unread(replied))
        seen = self.store.mark_seen(row["id"], "2026-12-08T10:00:00.000000Z")
        self.assertFalse(unread(seen))
        self.store.mark_reply(row["id"], "2026-12-08T11:00:00.000000Z")
        self.assertTrue(unread(self.store.get(row["id"])))
        self.store.mark_seen(row["id"], "2026-12-08T12:00:00.000000Z")
        self.assertFalse(unread(self.store.get(row["id"])))
        self.assertEqual(self.store.get(row["id"])["last_reply_at"], "2026-12-08T11:00:00.000000Z")
        with self.assertRaises(DomainError) as raised:
            self.store.mark_seen(row["id"], "")
        self.assertEqual(raised.exception.code, "validation_error")

    def test_the_same_reply_stamp_writes_nothing(self):
        with self.stamps():
            row = self.store.create("business-planner", "claude")
            once = self.store.mark_reply(row["id"], "2026-12-08T10:00:00.000000Z")
            twice = self.store.mark_reply(row["id"], "2026-12-08T10:00:00.000000Z")
        self.assertEqual(once, twice)

    # the client conversation

    def test_a_conversation_belongs_to_the_session_client(self):
        with self.stamps():
            row = self.store.create("business-planner", "codex")
            stored = self.store.set_conversation(row["id"], "codex", "0199c0de-0000-7000-8000-000000000000")
            self.assertEqual(stored["conversation_id"], "0199c0de-0000-7000-8000-000000000000")
            again = self.store.set_conversation(row["id"], "codex", "0199c0de-0000-7000-8000-000000000000")
            self.assertEqual(again["updated_at"], stored["updated_at"])
        with self.assertRaises(DomainError) as raised:
            self.store.set_conversation(row["id"], "claude", "0199c0de-0000-7000-8000-000000000000")
        self.assertEqual(raised.exception.code, "validation_error")

    # the name rule

    def test_the_owner_name_wins_and_the_model_name_is_not_kept(self):
        row = self.store.create("business-planner", "claude", name="Quarter plan")
        self.write_session_file(row, "---\nname: My own idea\nsummary: Working on the plan\n---\n")
        synced = self.store.sync_session_file(row["id"])
        self.assertEqual((synced["name"], synced["name_by"]), ("Quarter plan", "owner"))
        self.assertEqual(synced["summary"], "Working on the plan")
        self.assertEqual(self.fields(row), {"name": "Quarter plan", "summary": "Working on the plan"})

    def test_the_model_names_an_unnamed_session(self):
        row = self.store.create("business-planner", "claude")
        self.write_session_file(row, "---\nname: Untitled plan\nsummary: First pass\n---\n")
        synced = self.store.sync_session_file(row["id"])
        self.assertEqual((synced["name"], synced["name_by"], synced["summary"]),
                         ("Untitled plan", "self", "First pass"))

    def test_an_owner_rename_rewrites_only_the_name_line(self):
        row = self.store.create("business-planner", "claude", name="First")
        self.write_session_file(row,
                                "---\nname: First\nsummary: A summary\nnote: keep me\n---\n# Body\n")
        renamed = self.store.rename(row["id"], "Second")
        self.assertEqual((renamed["name"], renamed["name_by"]), ("Second", "owner"))
        text = self.session_file(row).read_text(encoding="utf-8")
        self.assertEqual(self.fields(row)["name"], "Second")
        self.assertIn("summary: A summary\n", text)
        self.assertIn("note: keep me\n", text)
        self.assertTrue(text.endswith("---\n# Body\n"))
        self.assertEqual(self.store.sync_session_file(row["id"])["name"], "Second")

    def test_renaming_to_nothing_lets_the_model_name_it_again(self):
        row = self.store.create("business-planner", "claude", name="First")
        cleared = self.store.rename(row["id"], "   ")
        self.assertEqual((cleared["name"], cleared["name_by"]), ("", None))
        self.write_session_file(row, "---\nname: Taken again\nsummary:\n---\n")
        self.assertEqual(self.store.sync_session_file(row["id"])["name_by"], "self")

    def test_a_name_that_needs_quoting_round_trips(self):
        row = self.store.create("business-planner", "claude")
        self.store.rename(row["id"], "Plan: Q1 #2")
        self.assertEqual(self.fields(row)["name"], "Plan: Q1 #2")
        self.assertEqual(self.store.sync_session_file(row["id"])["name"], "Plan: Q1 #2")

    def test_a_name_is_one_line_of_text(self):
        row = self.store.create("business-planner", "claude")
        for bad in ("two\nlines", "two\tlines", 7):
            with self.assertRaises(DomainError) as raised:
                self.store.rename(row["id"], bad)
            self.assertEqual(raised.exception.code, "validation_error")
        self.assertEqual(self.store.get(row["id"])["name"], "")

    def test_a_summary_is_taken_even_when_it_is_emptied(self):
        row = self.store.create("business-planner", "claude", name="Kept")
        self.write_session_file(row, "---\nname: Kept\nsummary: Something\n---\n")
        self.assertEqual(self.store.sync_session_file(row["id"])["summary"], "Something")
        self.write_session_file(row, "---\nname: Kept\nsummary:\n---\n")
        self.assertEqual(self.store.sync_session_file(row["id"])["summary"], "")

    def test_a_missing_or_unreadable_session_file_changes_nothing(self):
        with self.stamps():
            row = self.store.create("business-planner", "claude", name="Kept")
            before = self.store.get(row["id"])
            self.session_file(row).unlink()
            self.assertEqual(self.store.sync_session_file(row["id"]), before)
            for broken in ("not front matter at all\n", "---\nname: [unclosed\n---\n", "---\nname:\n"):
                self.write_session_file(row, broken)
                self.assertEqual(self.store.sync_session_file(row["id"]), before)
                self.assertEqual(self.session_file(row).read_text(encoding="utf-8"), broken)

    # the archive

    def test_archive_sets_the_flag_and_leaves_the_folder(self):
        with self.stamps():
            row = self.store.create("business-planner", "claude")
            archived = self.store.archive(row["id"])
            again = self.store.archive(row["id"])
        self.assertTrue(archived["archived"])
        self.assertEqual(again, archived)
        self.assertEqual(self.store.list(), [])
        self.assertEqual([stored["id"] for stored in self.store.list(include_archived=True)], [row["id"]])
        self.assertTrue(self.session_file(row).is_file())
        self.assertEqual(self.store.get(row["id"])["name"], "")
        self.assertEqual(self.store.work_folder(row["id"]), self.root / "work" / "business-planner" / row["id"])

    # the instance's two expert agent locations

    def test_the_instance_names_the_store_and_its_runtime(self):
        from qorqut.instance_paths import InstancePaths
        paths = InstancePaths(self.instance, {})
        self.assertEqual(paths.expert_agents, self.instance / "operations" / "expert-agents")
        self.assertEqual(paths.expert_agents_runtime,
                         self.instance / "operations" / ".runtime" / "expert-agents")

    # what the store refuses

    def test_create_refuses_a_class_id_that_is_not_a_folder_name(self):
        for bad in ("../escape", "Business", "", None, "with/slash"):
            with self.assertRaises(DomainError) as raised:
                self.store.create(bad, "claude")
            self.assertEqual(raised.exception.code, "validation_error")
        self.assertFalse(self.root.exists())

    def test_create_refuses_an_unknown_provider(self):
        for bad in ("openai", "", None):
            with self.assertRaises(DomainError) as raised:
                self.store.create("business-planner", bad)
            self.assertEqual(raised.exception.code, "validation_error")
        self.assertFalse(self.root.exists())

    def test_a_damaged_index_is_an_error_not_an_empty_store(self):
        self.store.create("business-planner", "claude")
        for damaged in ("{", "[]", '{"schema_version": 2, "sessions": []}',
                        '{"schema_version": 1, "sessions": [{"id": "../../etc", "class": "business-planner"}]}'):
            (self.root / "index.json").write_text(damaged, encoding="utf-8")
            with self.assertRaises(DomainError) as raised:
                self.store.list()
            self.assertEqual(raised.exception.code, "operation_failed")
        # a write does not replace an index it cannot read
        self.assertEqual((self.root / "index.json").read_text(encoding="utf-8"), damaged)

    # two writers

    def test_two_stores_writing_at_once_keep_both_rows(self):
        other = SessionStore(self.root)
        original = SessionStore._read

        def slow_read(store):
            # A slow read widens the read-modify-write window: without the lock the second writer's read is stale.
            document = original(store)
            time.sleep(0.002)
            return document

        started = threading.Barrier(2)

        def create_many(store):
            started.wait()
            for _ in range(8):
                store.create("business-planner", "claude")

        with mock.patch.object(SessionStore, "_read", slow_read):
            threads = [threading.Thread(target=create_many, args=(self.store,)),
                       threading.Thread(target=create_many, args=(other,))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        stored = [row["id"] for row in self.index()["sessions"]]
        self.assertEqual(len(stored), 16)
        self.assertEqual(len(set(stored)), 16)
        self.assertEqual(len(self.store.list()), 16)
        for session_id in stored:
            self.assertTrue(self.store.work_folder(session_id).is_dir())


if __name__ == "__main__":
    unittest.main()