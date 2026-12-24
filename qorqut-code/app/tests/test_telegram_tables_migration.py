"""The one-time offline adoption of Telegram's tables (``qorqut.migration.telegram_tables``).

A synthetic store made while the old-format Telegram was selected keeps the bridge's nine tables as frozen storage, with the
foreign keys and the ``json_each`` trigger the contract refuses. Inspection recognises it and reads its counts; apply rewrites
the nine tables once, keeping every row and rowid, writes Telegram's record row, and leaves a store that opens with no Telegram
selected. A failure inside the rebuild leaves the store exactly as it was; the copy is the way back.
"""
from contextlib import closing
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "telegram" / "code"))

from qorqut.bootstrap import extension_tables as making
from qorqut.composition import retired_storage
from qorqut.composition.assembly import host_assembly
from qorqut.composition.extension_tables import contribution_of, recorded, row_of
from qorqut.extensions import NO_EXTENSIONS, ExtensionSet
from qorqut.instance_paths import InstancePaths
from qorqut.migration import telegram_tables
from qorqut.service.changes import ChangeFeed
from qorqut.service.ownership import InstanceOwnership
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.specs import TableSpec
from qorqut_telegram import outbox, store
from telegram_predecessor import predecessor

NOW = "2026-11-01T09:00:00.000000Z"
LATER = "2026-11-01T10:00:00.000000Z"
EXPIRES = "2026-11-02T09:00:00.000000Z"
TABLES = ("telegram_state", "telegram_updates", "telegram_messages", "telegram_outbox", "telegram_events",
          "telegram_signoff_posts", "telegram_owner_inputs", "telegram_cleanup_jobs", "telegram_file_payloads")
FROZEN = {"telegram", "telegram-media"}
CHAT = NS(name="ordubashy", chat_id=101, message_thread_id=None)
WRITER = NS(now=lambda: NOW, check_binding=lambda uow: {}, config=NS(binding_fingerprint=lambda: "f" * 64))


def rows_of(path):
    """Every row of the nine tables with its rowid, in rowid order."""
    with closing(sqlite3.connect(path)) as connection:
        return {table: connection.execute(f'SELECT rowid, * FROM "{table}" ORDER BY rowid').fetchall() for table in TABLES}


def digests(path):
    """``{table: (rows, sha256 of every row)}``: the values the rebuild promises to keep."""
    with closing(sqlite3.connect(path)) as connection:
        found = {}
        for table in TABLES:
            rows = connection.execute(f'SELECT rowid, * FROM "{table}" ORDER BY rowid').fetchall()
            digest = hashlib.sha256()
            for row in rows:
                digest.update(repr(row).encode())
            found[table] = (len(rows), digest.hexdigest())
        return found


def counts(path):
    with closing(sqlite3.connect(path)) as connection:
        return {table: connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] for table in TABLES}


def digest_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class StoreCase(unittest.TestCase):
    """A synthetic instance whose store was made while the old-format Telegram was selected, with rows in all nine tables."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        from qorqut_system import private_files
        private_files.make_private_directory(self.root / "instance", parents=True)
        (self.root / "instance" / "operations" / ".runtime").mkdir(parents=True, mode=0o700)
        self.paths = InstancePaths(self.root / "instance", {})
        self.path = self.paths.database
        # The selection this store was made with: Telegram as a host extension, and the storage it gave then.
        database = Database(self.path, assembly=host_assembly(ChangeFeed(), ExtensionSet((predecessor(),)))).initialize_target()
        try:
            self.populate(database)
        finally:
            database.close()
        self.before = rows_of(self.path)
        self.before_counts = counts(self.path)
        self.before_digests = digests(self.path)

    def populate(self, database):
        self.owner, self.agent, self.installation = new_id(), new_id(), new_id()
        self.payload_id = "a" * 32
        with database.transaction() as uow:
            uow.repository("principals").insert({"id": self.owner, "kind": "human", "display_name": "Owner"})
            uow.repository("principals").insert({"id": self.agent, "kind": "agent", "display_name": "Ordubashy"})
            uow.connection.execute(
                "INSERT INTO signoffs (id, review_project_id, review_scope_kind, proposer_principal_id, operation_name, "
                "operation_version, proposal_revision, payload_hash, change_set, preview_json, expected_targets_json, "
                "policy_binding_json, affected_scope_json, state, status_revision, updated_sequence, created_at, updated_at) "
                "VALUES ('signoff-1', NULL, 'global', ?, 'telegram_send', 1, 1, ?, x'00', '{}', '{}', '{}', '{}', "
                "'pending', 1, 1, ?, ?)", (self.agent, "0" * 64, NOW, NOW))
            # The integration state: its immutable bot and installation identity, its pin and its poll cursor.
            uow.repository("telegram_state").insert({
                "id": "telegram", "bot_id": 10, "installation_id": self.installation,
                "owner_principal_id": self.owner, "owner_telegram_user_id": 123, "config_generation": 1,
                "binding_fingerprint": "f" * 64, "binding_effective_at": NOW, "activation_at": NOW,
                "poll_offset": 5, "created_at": NOW, "updated_at": NOW})
            uow.repository("telegram_updates").insert({
                "bot_id": 10, "update_id": 1, "kind": "message", "chat_id": 101, "message_id": 5,
                "normalized_json": {"kind": "message"}, "state": "done", "processed_at": NOW,
                "received_at": NOW, "created_at": NOW, "updated_at": NOW})
            message = store.insert_message(uow, direction="outbound", chat=CHAT, purpose="update", body="caption",
                                           now=NOW, agent_id=self.agent)
            inbound = store.insert_message(uow, direction="inbound", chat=CHAT, purpose="owner", body="hello",
                                           now=NOW, agent_id=self.agent)
            uow.repository("telegram_events").insert({
                "producer_id": "owner", "event_key": "disk", "state": "firing", "content_hash": "d" * 64,
                "message_id": message["id"], "occurrences": 2, "first_seen_at": NOW, "last_changed_at": NOW,
                "created_at": NOW, "updated_at": NOW})
            uow.repository("telegram_signoff_posts").insert({
                "id": new_id(), "signoff_id": "signoff-1", "generation": 1, "category": "internal_change",
                "proposal_revision": 1, "payload_hash": "b" * 64, "expected_status_revision": 1, "input_form": "action",
                "state": "queued", "message_id": message["id"], "activation_at": NOW, "created_at": NOW, "updated_at": NOW})
            uow.repository("telegram_owner_inputs").insert({
                "id": new_id(), "purpose": "owner_message", "correlation_id": "correlation", "message_id": inbound["id"],
                "agent_id": self.agent, "owner_principal_id": self.owner, "config_generation": 1,
                "binding_fingerprint": "f" * 64, "target_fingerprint": "t" * 64, "state": "queued",
                "created_at": NOW, "updated_at": NOW})
            uow.repository("telegram_cleanup_jobs").insert({
                "id": new_id(), "message_id": inbound["id"], "reason": "delivered", "state": "queued",
                "created_at": NOW, "updated_at": NOW})
            # One queued text send beside the attachment's own entry.
            store.enqueue(uow, CHAT, 1, "f" * 64, source_kind="agent", source_key="text-1", payload={"text": "hi"}, now=NOW)
            # The outbound file: the real writer's message and outbox entry, the payload sealed ready, then attached.
            _, entry, made = outbox.enqueue_file(WRITER, uow, CHAT, caption="caption", purpose="update",
                                                 send_as="document", payload_id=self.payload_id, agent_id=self.agent)
            self.assertTrue(made)
            row = uow.repository("telegram_file_payloads").insert({
                "id": self.payload_id, "installation_id": self.installation, "principal_id": self.agent,
                "operation_name": "telegram_send_file", "request_key": "request-" + self.payload_id,
                "arguments_hash": "a" * 64, "source_binding_json": {"version": 1}, "expected_sha256": "b" * 64,
                "filename": "file.txt", "send_as": "document",
                "storage_name": hashlib.sha256(self.payload_id.encode()).hexdigest()[:32], "max_bytes": 50_000_000,
                "reserved_bytes": 50_000_000, "state": "staging", "lease_owner": "d" * 32,
                "lease_expires_at": LATER, "expires_at": EXPIRES, "created_at": NOW, "updated_at": NOW})
            uow.repository("telegram_file_payloads").update(self.payload_id, {
                "state": "ready", "size_bytes": 7, "reserved_bytes": 7, "sha256": "b" * 64, "metadata_json": {},
                "sealed_at": NOW, "lease_owner": None, "lease_expires_at": None}, expected_revision=row["revision"])
            self.attachment = (entry["message_id"], entry["id"])

    def attach_payload(self):
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute("SELECT revision FROM telegram_file_payloads WHERE id=?", (self.payload_id,)).fetchone()
            connection.execute(
                "UPDATE telegram_file_payloads SET state='attached', message_id=?, outbox_id=?, attached_at=?, revision=? "
                "WHERE id=?", (self.attachment[0], self.attachment[1], NOW, row[0] + 1, self.payload_id))
            connection.commit()

    def opened(self, selection=NO_EXTENSIONS):
        tables = recorded(self.path)
        return Database(self.path, assembly=host_assembly(ChangeFeed(), selection, tables=tables)).open_existing()


class InspectTest(StoreCase):
    def test_the_store_opens_with_no_telegram_selected_and_composes_the_frozen_storage(self):
        self.assertEqual([item.owner for item in recorded(self.path)], ["telegram", "telegram-media"])
        database = self.opened()
        self.assertTrue(FROZEN <= set(database.assembly.owners))
        self.assertTrue(set(TABLES) <= set(database.assembly.tables))
        database.close()

    def test_inspect_reports_the_predecessor_and_its_counts_and_changes_nothing(self):
        before, digest = rows_of(self.path), digest_of(self.path)
        report = telegram_tables.inspect(self.paths)
        self.assertEqual(report["state"], "predecessor")
        self.assertEqual(report["counts"], self.before_counts)
        self.assertEqual(set(report["counts"]), set(TABLES))
        self.assertTrue(all(count >= 1 for count in report["counts"].values()))
        self.assertIn("table telegram_state", report["additions"]["changed"])
        self.assertEqual(rows_of(self.path), before)
        self.assertEqual(digest_of(self.path), digest)

    def test_inspect_refuses_a_store_that_never_had_them(self):
        self.path.replace(self.root / "had.sqlite3")
        Database(self.path, assembly=host_assembly(ChangeFeed())).initialize_target().close()
        with self.assertRaises(DomainError) as refused:
            telegram_tables.inspect(self.paths)
        self.assertIn("carries none of Telegram's nine tables", refused.exception.message)


class FolderTest(StoreCase):
    """The command as a release runs it: Telegram's package is not installed, so its declaration comes from the built-in
    folder beside the ``app`` component."""

    def run_command(self, *extra):
        import json, os, subprocess, sys
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(entry for entry in env.get("PYTHONPATH", "").split(os.pathsep)
                                            if "extensions/telegram" not in entry.replace(os.sep, "/"))
        probe = subprocess.run([sys.executable, "-B", "-c", "import importlib.util, sys; "
                                "sys.exit(importlib.util.find_spec('qorqut_telegram') is not None)"], env=env)
        if probe.returncode != 0:
            self.skipTest("a qorqut_telegram package is installed in this Python environment")
        done = subprocess.run([sys.executable, "-B", "-m", "qorqut.migration.telegram_tables", "inspect",
                               "--instance-root", str(self.root / "instance"), *extra],
                              env=env, capture_output=True, text=True, timeout=50)
        return json.loads(done.stdout)

    def test_the_declaration_comes_from_the_built_in_folder_beside_the_app(self):
        app = Path(__file__).resolve().parents[1]
        answer = self.run_command("--component", f"app={app}")
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["result"]["state"], "predecessor")
        self.assertEqual(answer["result"]["counts"], self.before_counts)

    def test_without_the_app_component_it_says_what_to_give(self):
        answer = self.run_command()
        self.assertFalse(answer["ok"])
        self.assertIn("--component app=", answer["error"]["message"])


class AdoptionTest(StoreCase):
    def test_apply_rewrites_the_tables_once_records_them_and_keeps_every_row(self):
        self.attach_payload()
        self.before = rows_of(self.path)
        self.before_digests = digests(self.path)
        report = telegram_tables.apply(self.paths)
        self.assertTrue(report["applied"])
        self.assertFalse(report["already_migrated"])
        self.assertTrue(Path(report["backup"]["path"]).is_file())
        # Every row and every rowid is the one it was, and the eight other tables' data is untouched.
        self.assertEqual(rows_of(self.path), self.before)
        self.assertEqual(digests(self.path), self.before_digests)
        self.assertEqual(counts(self.path), self.before_counts)
        # The record names Telegram's row, and only that: the frozen storage is gone from the composition.
        gave = recorded(self.path)
        self.assertEqual([item.owner for item in gave], ["extensiontables", "extension.telegram"])
        self.assertEqual(contribution_of(telegram_tables.RECORD_ROW), gave[-1])
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT id, version, contribution FROM extensiontables").fetchall(),
                             [(telegram_tables.RECORD_ROW["id"], telegram_tables.RECORD_ROW["version"],
                               telegram_tables.RECORD_ROW["contribution"])])
        database = self.opened()
        self.assertEqual(database.assembly.target, host_assembly(ChangeFeed(), NO_EXTENSIONS, tables=gave).target)
        self.assertFalse(FROZEN & set(database.assembly.owners))
        database.close()
        # The catalogue is the declared one: no reference outside the nine tables, no json_each.
        with closing(sqlite3.connect(self.path)) as connection:
            for (sql,) in connection.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name LIKE 'telegram_%'"):
                self.assertNotIn("REFERENCES principals", sql)
                self.assertNotIn("REFERENCES signoffs", sql)
                self.assertNotIn("json_each", sql)

    def test_the_immutable_and_no_delete_triggers_still_refuse_a_change_after_the_rebuild(self):
        telegram_tables.apply(self.paths)
        with closing(sqlite3.connect(self.path)) as connection:
            for statement in ("UPDATE telegram_state SET bot_id = 11",
                              "UPDATE telegram_state SET poll_offset = 1",
                              "DELETE FROM telegram_messages",
                              "DELETE FROM telegram_file_payloads"):
                with self.subTest(statement), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(statement)
            # The stored values themselves are unchanged.
            self.assertEqual(connection.execute("SELECT bot_id, poll_offset FROM telegram_state").fetchone(), (10, 5))

    def test_a_second_apply_is_a_validated_no_op_and_makes_no_copy(self):
        first = telegram_tables.apply(self.paths)
        rows, digest = rows_of(self.path), digests(self.path)
        copies = sorted((self.root / "instance" / "extension-backups" / "telegram-tables").iterdir())
        second = telegram_tables.apply(self.paths)
        self.assertEqual((second["applied"], second["already_migrated"], second["backup"]), (False, True, None))
        self.assertEqual(rows_of(self.path), rows)
        self.assertEqual(digests(self.path), digest)
        self.assertEqual(sorted((self.root / "instance" / "extension-backups" / "telegram-tables").iterdir()), copies)
        # The copy is the store as it was: it opens as the frozen-storage predecessor of this adoption.
        predecessor = host_assembly(ChangeFeed(), NO_EXTENSIONS, tables=retired_storage.GROUPS["telegram"])
        Database(Path(first["backup"]["path"]), assembly=predecessor).open_existing().close()
        # Inspection says the store is at the target, with the same rows.
        report = telegram_tables.inspect(self.paths)
        self.assertEqual((report["state"], report["counts"]), ("target", counts(self.path)))

    def test_apply_refuses_while_the_instance_lifetime_is_owned(self):
        digest = digest_of(self.path)
        ownership = InstanceOwnership(self.paths).acquire()
        try:
            with self.assertRaises(DomainError) as refused:
                telegram_tables.apply(self.paths)
            self.assertEqual(refused.exception.code, "instance_in_use")
        finally:
            ownership.release()
        self.assertEqual(digest_of(self.path), digest)
        self.assertFalse([item for item in (self.root / "instance" / "extension-backups").rglob("*.sqlite3")])

    def test_a_failure_inside_the_rebuild_leaves_the_store_as_it_was(self):
        digest = digest_of(self.path)
        with mock.patch.object(telegram_tables, "OTHER_STATEMENTS",
                               (*telegram_tables.OTHER_STATEMENTS, "CREATE TRIGGER telegram_fault NONSENSE")):
            with self.assertRaises(DomainError):
                telegram_tables.apply(self.paths)
        self.assertEqual(digest_of(self.path), digest)
        self.assertEqual(rows_of(self.path), self.before)
        self.assertEqual(digests(self.path), self.before_digests)
        self.assertEqual([item.owner for item in recorded(self.path)], ["telegram", "telegram-media"])


class StartTest(unittest.TestCase):
    """A start whose loaded extension still has its frozen storage in the store: it is refused with the command that adopts it."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        from qorqut_system import private_files
        private_files.make_private_directory(self.root / "instance", parents=True)
        (self.root / "instance" / "operations" / ".runtime").mkdir(parents=True, mode=0o700)
        self.paths = InstancePaths(self.root / "instance", {})
        self.path = self.paths.database
        Database(self.path, assembly=host_assembly(ChangeFeed())).initialize_target().close()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("CREATE TABLE fixture_marker (id TEXT PRIMARY KEY)")
            connection.commit()
        self.digest = digest_of(self.path)

    def make(self):
        row = row_of("fixture", "1.0.0", (StorageContribution(
            "fixture", {"fixture_marker": TableSpec(("id",))},
            schema=("CREATE TABLE fixture_marker (id TEXT PRIMARY KEY)",)),))
        markers = {**retired_storage.MARKERS, "fixture": "fixture_marker"}
        adoption = {**retired_storage.ADOPTION, "fixture": "python -m qorqut.migration.fixture_tables"}
        with mock.patch.object(retired_storage, "MARKERS", markers), \
                mock.patch.object(retired_storage, "ADOPTION", adoption):
            return making.make(self.paths, NO_EXTENSIONS, {"fixture": NS(tables=row)})

    def test_a_loaded_extension_whose_tables_the_store_carries_as_frozen_storage_is_not_made_but_needs_attention(self):
        refused = self.make()
        self.assertEqual(set(refused), {"fixture"})
        self.assertIn("python -m qorqut.migration.fixture_tables inspect, then python -m qorqut.migration.fixture_tables "
                      "apply", refused["fixture"])
        # Nothing was written: no copy, no table, no record row.
        self.assertEqual(digest_of(self.path), self.digest)


if __name__ == "__main__":
    unittest.main()