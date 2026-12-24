"""Telegram's tables declared to the extension contract (``qorqut_telegram.tables``).

One storage contribution of nine tables that the real rule-11 checker accepts, today's statements with only the two things
the contract refuses taken out (plus Telegram's own ``callback_query`` update kind); and the attach trigger's envelope check,
which no longer uses ``json_each`` and accepts exactly the canonical envelope the outbox writer stores.

The last test class is the start path: the built-in folder a start finds has its tables made from ``tables()`` in a new store,
and a store that already carries them as frozen storage is not made anew but needs the offline adoption.
"""
from contextlib import closing
from pathlib import Path
import hashlib
import logging
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace as NS

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "telegram" / "code"))

from qorqut import extension_contract
from qorqut.bootstrap import extension_tables as making
from qorqut.composition.assembly import host_assembly
from qorqut.composition.extension_tables import (check_statements, contribution_of, recorded, record_contribution, row_of)
from qorqut.extensions import ExtensionSet, NO_EXTENSIONS
from qorqut.extension_registry import Loaded
from qorqut.instance_paths import InstancePaths
from qorqut.migration import telegram_tables
from qorqut.service.changes import ChangeFeed
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.storage.database import Database
from qorqut_telegram import media_schema, outbox, schema, store, tables
from qorqut_telegram.extension import Telegram
from telegram_predecessor import predecessor

NOW = "2026-11-01T09:00:00.000000Z"
LATER = "2026-11-01T10:00:00.000000Z"
EXPIRES = "2026-11-02T09:00:00.000000Z"
PAYLOAD_ROW = row_of("telegram", tables.VERSION, (tables.contribution(),))
DECLARED = contribution_of(PAYLOAD_ROW)
CHAT = NS(name="ordubashy", chat_id=101, message_thread_id=None)
# The folder this tree ships Telegram in: the one a start finds beside the app, as a download has it.
FOLDER = Path(__file__).resolve().parents[2] / "extensions" / "telegram"


def declared_objects():
    return check_statements("telegram", tables.SCHEMA)


def canonical_envelope(payload_id):
    """The text the store writes for one payload envelope: ``canonical_bytes`` sorts the keys."""
    from qorqut_operations.contracts import canonical_bytes
    return canonical_bytes({"version": 1, "payload_id": payload_id}).decode("utf-8")


class DeclarationTest(unittest.TestCase):
    def test_the_declaration_is_one_contribution_of_nine_tables_the_checker_accepts(self):
        contribution = tables.contribution()
        self.assertEqual(contribution.owner, "telegram")
        made = declared_objects()
        self.assertEqual({name for kind, name in made if kind == "table"}, {
            "telegram_state", "telegram_updates", "telegram_messages", "telegram_outbox", "telegram_events",
            "telegram_signoff_posts", "telegram_owner_inputs", "telegram_cleanup_jobs", "telegram_file_payloads"})
        # The canonical record row of the declaration, and the contribution it turns back into, are the same storage again.
        back = contribution_of(row_of("telegram", tables.VERSION, (contribution,)))
        self.assertEqual((back.owner, back.tables, back.immutable_fields, tuple(back.schema)),
                         (f"extension.telegram", contribution.tables, contribution.immutable_fields,
                          tuple(contribution.schema)))

    def test_the_declared_version_is_the_manifest_version_a_start_records(self):
        # A start records the row with the folder's manifest version and the offline adoption with ``tables.VERSION``: the
        # two must name the same release, or a fresh store and an adopted one record different rows for the same tables.
        self.assertEqual(tables.VERSION, extension_contract.load_manifest(FOLDER).version)

    def test_telegram_declares_it_with_tables_and_gives_no_storage_of_its_own(self):
        from qorqut_telegram.extension import Telegram
        extension = Telegram()
        self.assertEqual(extension.tables(), (tables.contribution(),))
        # A store made while Telegram was a host extension keeps what it gave then as the frozen copy
        # (``retired_storage``); the extension itself declares only its tables, so a start makes them from the declaration.
        self.assertEqual(extension.storage(), ())

    def test_nothing_it_creates_refers_outside_the_nine_tables_or_counts_json(self):
        connection = sqlite3.connect(":memory:")
        try:
            for statement in tables.SCHEMA:
                connection.execute(statement)
            own = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertEqual(len(own), 9)
            for table in sorted(own):
                outside = {row[2] for row in connection.execute(f"PRAGMA foreign_key_list({table!r})")} - own
                self.assertEqual(outside, set(), table)
            for (sql,) in connection.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"):
                self.assertNotIn("json_each", sql)
                self.assertNotIn("REFERENCES principals", sql)
                self.assertNotIn("REFERENCES signoffs", sql)
        finally:
            connection.close()

    def test_it_is_today_s_host_storage_with_only_the_two_contract_refusals_taken_out(self):
        # The two spellings rule 11 refuses: every foreign key that reaches outside the nine tables, and the one table-valued
        # function a trigger may not use. Nothing else is changed, and the statements keep their order.
        today = (*schema.SCHEMA, *media_schema.SCHEMA)
        expected = []
        # Telegram's own addition beside the two removals: a Signoff card's button press is its own update kind.
        kinds = ("CHECK(kind IN ('message','message_reaction','ignored'))",
                 "CHECK(kind IN ('message','message_reaction','callback_query','ignored'))")
        for statement in today:
            for clause in (" REFERENCES principals(id)", " REFERENCES signoffs(id)"):
                statement = statement.replace(clause, "")
            expected.append(statement.replace(*kinds).replace(
                "              (SELECT count(*) FROM json_each(o.payload_json)) = 2",
                "              json(o.payload_json) = json_object('payload_id', NEW.id, 'version', 1)"))
        self.assertEqual(tuple(tables.SCHEMA), tuple(expected))
        self.assertEqual(tables.TABLE_SPECS, {**schema.TABLE_SPECS, **media_schema.TABLE_SPECS})
        self.assertEqual(tables.IMMUTABLE_FIELDS, {**schema.IMMUTABLE_FIELDS, **media_schema.IMMUTABLE_FIELDS})


class AttachTriggerTest(unittest.TestCase):
    """The attach trigger on a store whose tables are the declaration: the real writer's envelope attaches, a changed one does
    not."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name).resolve() / "operations.sqlite3"
        assembly = host_assembly(ChangeFeed(), NO_EXTENSIONS, tables=(record_contribution(), DECLARED))
        self.database = Database(self.path, assembly=assembly).initialize_target()
        self.addCleanup(self.database.close)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("INSERT INTO extensiontables (id, version, contribution) VALUES (?, ?, ?)",
                               (PAYLOAD_ROW["id"], PAYLOAD_ROW["version"], PAYLOAD_ROW["contribution"]))
            connection.commit()
        self.owner, self.agent, self.installation = new_id(), new_id(), new_id()
        with self.database.transaction() as uow:
            uow.repository("principals").insert({"id": self.owner, "kind": "human", "display_name": "Owner"})
            uow.repository("principals").insert({"id": self.agent, "kind": "agent", "display_name": "Ordubashy"})
        self.bridge = NS(now=lambda: NOW, check_binding=lambda uow: {},
                         config=NS(binding_fingerprint=lambda: "f" * 64))

    def staged(self, payload_id):
        """One sealed payload row, made the way the payload store makes it: staging, then sealed ready."""
        values = {
            "id": payload_id, "installation_id": self.installation, "principal_id": self.agent,
            "operation_name": "telegram_send_file", "request_key": "request-" + payload_id,
            "arguments_hash": "a" * 64, "source_binding_json": {"version": 1}, "expected_sha256": "b" * 64,
            "filename": "file.txt", "send_as": "document", "storage_name": hashlib.sha256(payload_id.encode()).hexdigest()[:32],
            "max_bytes": 50_000_000,
            "reserved_bytes": 50_000_000, "state": "staging", "lease_owner": "d" * 32,
            "lease_expires_at": LATER, "expires_at": EXPIRES, "created_at": NOW, "updated_at": NOW}
        with self.database.transaction() as uow:
            row = uow.repository("telegram_file_payloads").insert(values)
            return uow.repository("telegram_file_payloads").update(payload_id, {
                "state": "ready", "size_bytes": 7, "reserved_bytes": 7, "sha256": "b" * 64, "metadata_json": {},
                "sealed_at": NOW, "lease_owner": None, "lease_expires_at": None}, expected_revision=row["revision"])

    def written(self, payload_id):
        """The message and agent_file outbox entry the real writer makes, with the envelope it stores."""
        with self.database.transaction() as uow:
            message, entry, made = outbox.enqueue_file(self.bridge, uow, CHAT, caption="caption", purpose="update",
                                                       send_as="document", payload_id=payload_id, agent_id=self.agent)
            self.assertTrue(made)
            return message["id"], entry["id"], entry["payload_json"]

    def attach(self, payload_id, message_id, outbox_id):
        with self.database.transaction() as uow:
            row = uow.repository("telegram_file_payloads").get(payload_id)
            uow.repository("telegram_file_payloads").update(payload_id, {
                "state": "attached", "message_id": message_id, "outbox_id": outbox_id, "attached_at": NOW},
                expected_revision=row["revision"])

    def hand_written(self, payload_id, text):
        """A message and a queued agent_file entry whose envelope is not the one the store writes (it could not be: the
        outbox identity trigger refuses to change a stored envelope)."""
        with self.database.transaction() as uow:
            message = store.insert_message(uow, direction="outbound", chat=CHAT, purpose="update", body="caption",
                                           now=NOW, agent_id=self.agent)
        outbox_id = new_id()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute(
                "INSERT INTO telegram_outbox (id, chat_name, chat_id, message_thread_id, kind, source_kind, source_key, "
                "message_id, payload_json, state, binding_fingerprint, config_generation, agent_id, created_at, updated_at) "
                "VALUES (?, 'ordubashy', 101, NULL, 'document', 'agent_file', ?, ?, ?, 'queued', ?, 1, ?, ?, ?)",
                (outbox_id, payload_id, message["id"], text, "f" * 64, self.agent, NOW, NOW))
            connection.commit()
        return message["id"], outbox_id

    def test_the_envelope_the_real_writer_stores_is_the_canonical_one_and_it_attaches(self):
        payload_id = "1" * 32
        row = self.staged(payload_id)
        message_id, outbox_id, envelope = self.written(payload_id)
        self.assertEqual(envelope, {"version": 1, "payload_id": payload_id})
        with closing(sqlite3.connect(self.path)) as connection:
            stored, = connection.execute("SELECT payload_json FROM telegram_outbox WHERE id=?", (outbox_id,)).fetchone()
        self.assertEqual(stored, canonical_envelope(payload_id))
        self.assertEqual(stored, '{"payload_id":"%s","version":1}' % payload_id)
        self.attach(payload_id, message_id, outbox_id)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT state FROM telegram_file_payloads WHERE id=?", (payload_id,)).fetchone(),
                             ("attached",))
        self.assertEqual(row["state"], "ready")

    def test_three_keys_and_another_key_order_are_refused(self):
        cases = {
            "a third key": ('{"extra":0,"payload_id":"%s","version":1}', False),
            "another key order": ('{"version":1,"payload_id":"%s"}', False),
            "a version that is not the integer one": ('{"payload_id":"%s","version":2}', False),
            "not the payload's id": ('{"payload_id":"%s","version":1}', True),
        }
        for index, (name, (template, other_id)) in enumerate(cases.items()):
            with self.subTest(name):
                payload_id = f"{index + 2}" * 32
                self.staged(payload_id)
                message_id, outbox_id = self.hand_written(payload_id, template % ("9" * 32 if other_id else payload_id))
                # The store's write unit reports the trigger's refusal as a storage refusal.
                with self.assertRaises(DomainError):
                    self.attach(payload_id, message_id, outbox_id)
                with closing(sqlite3.connect(self.path)) as connection:
                    self.assertEqual(connection.execute("SELECT state FROM telegram_file_payloads WHERE id=?",
                                                        (payload_id,)).fetchone(), ("ready",))


class StartOfTheBuiltInFolderTest(unittest.TestCase):
    """The start path of the folder this app ships: a new store gets Telegram's tables, and a store that already carries them
    as frozen storage is not made anew but needs the offline adoption."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        from qorqut_system import private_files
        private_files.make_private_directory(self.root / "instance", parents=True)
        (self.root / "instance" / "operations" / ".runtime").mkdir(parents=True, mode=0o700)
        self.paths = InstancePaths(self.root / "instance", {})
        self.path = self.paths.database
        # What a start has loaded for the real folder: its manifest read from there, and the row of the tables its own code
        # declares (extension_registry.declared_tables, which a start hands to ``making.make``).
        self.manifest = extension_contract.load_manifest(FOLDER)
        self.extension = Telegram()
        self.row = row_of(self.manifest.id, self.manifest.version, self.extension.tables())
        self.loaded = {self.manifest.id: Loaded(self.extension, (), FOLDER, self.row)}

    def new_store(self):
        Database(self.path, assembly=host_assembly(ChangeFeed())).initialize_target().close()

    def predecessor_store(self):
        """The store an installation made while Telegram was a host extension has: its frozen storage, and no record row."""
        Database(self.path, assembly=host_assembly(ChangeFeed(), ExtensionSet((predecessor(),)))).initialize_target().close()

    def make(self):
        """The start's own step (``qorqut.bootstrap.extension_tables.make``): ``{id: note}`` for each extension it refused."""
        with self.assertLogs("qorqut.bootstrap.extension_tables", logging.WARNING):
            return making.make(self.paths, NO_EXTENSIONS, self.loaded)

    def store(self, query):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute(query).fetchall()

    def digest(self):
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_a_new_store_gets_the_nine_tables_and_the_row_the_offline_adoption_writes(self):
        self.new_store()
        self.assertEqual(self.make(), {})
        # The row the folder declares is the one the adoption writes: a new store and an adopted one are the same store.
        self.assertEqual(self.row, telegram_tables.RECORD_ROW)
        made = {name for (name,) in self.store("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertEqual(made & set(tables.TABLE_SPECS), set(tables.TABLE_SPECS))
        self.assertEqual(self.store("SELECT id, version, contribution FROM extensiontables"),
                         [(telegram_tables.RECORD_ROW["id"], telegram_tables.RECORD_ROW["version"],
                           telegram_tables.RECORD_ROW["contribution"])])
        # The record composes the declaration from then on, and the frozen storage is not composed at all.
        self.assertEqual([item.owner for item in recorded(self.path)], ["extensiontables", "extension.telegram"])

    def test_a_store_that_already_carries_them_is_not_made_anew_and_needs_the_adoption_command(self):
        self.predecessor_store()
        digest = self.digest()
        refused = self.make()
        self.assertEqual(set(refused), {"telegram"})
        self.assertIn("python -m qorqut.migration.telegram_tables inspect, then python -m qorqut.migration.telegram_tables "
                      "apply", refused["telegram"])
        # Nothing was made: no record row, no copy of the store, and the store is as it was.
        self.assertEqual(self.digest(), digest)
        self.assertEqual(self.store("SELECT name FROM sqlite_master WHERE name = 'extensiontables'"), [])
        self.assertEqual([item.owner for item in recorded(self.path)], ["telegram", "telegram-media"])
        self.assertFalse((self.root / "instance" / "extension-backups").exists())


if __name__ == "__main__":
    unittest.main()