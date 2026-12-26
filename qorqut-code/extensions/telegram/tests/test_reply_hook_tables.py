"""The tables the Telegram reply hook reads are the ones it declares, so the owner's reply tags can follow them alone."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from qorqut_operations.contracts import new_id
from qorqut_operations.storage.database import Database
from qorqut.composition.assembly import host_assembly
from qorqut.extensions import Extension, ExtensionSet
from qorqut.service.changes import ChangeFeed
from telegram_store import StoredTelegram

NOW = "2026-11-01T09:00:00.000000Z"


class ReplyHookTableTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.extension = StoredTelegram()
        self.database = Database(Path(temporary.name) / "operations.sqlite",
                                 assembly=host_assembly(ChangeFeed(), ExtensionSet((self.extension,)))).initialize_target()
        self.addCleanup(self.database.close)
        agent = new_id()
        with self.database.transaction() as uow:
            uow.repository("principals").insert({"id": agent, "kind": "agent", "display_name": "agent"})
            uow.repository("agent_profiles", project_id=None).insert({"agent_id": agent, "principal_id": agent,
                "name": "ordubashy", "workspace": "agent", "status": "active",
                "profile_json": {"name": "ordubashy", "status": "active", "role": {"id": "ordubashy"}, "runtime": "test",
                                 "scope": {"kind": "ecosystem", "global_capabilities": ["read_global_context"]}}})
            uow.connection.execute("INSERT INTO telegram_messages(id,direction,chat_name,chat_id,agent_id,purpose,body,occurred_at,created_at,"
                                   "updated_at) VALUES(?,'outbound','ordubashy',101,?,'reply','A reply',?,?,?)", (new_id(), agent, NOW, NOW, NOW))

    def test_the_hook_says_which_tables_it_reads_and_reads_no_others(self):
        declared = self.extension.reply_notification_tables
        self.assertEqual(declared, frozenset({"telegram_messages", "agent_profiles", "principals"}))
        seen = set()

        def authorizer(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ and table:
                seen.add(table)
            return sqlite3.SQLITE_OK
        with self.database.read() as uow:
            uow.connection.set_authorizer(authorizer)
            try:
                items = self.extension.reply_notifications(uow)
            finally:
                uow.connection.set_authorizer(None)
            tables = {row[0] for row in uow.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual([item["text"] for item in items], ["A reply"])
        self.assertEqual((seen & tables) - declared, set())
        self.assertIn("telegram_messages", seen)

    def test_the_hook_overrides_the_base_class_so_a_declaration_is_required(self):
        self.assertIsNot(type(self.extension).reply_notifications, Extension.reply_notifications)


if __name__ == "__main__":
    unittest.main()
