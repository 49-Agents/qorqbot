"""The storage of the Content sessions, kept after their code was taken out (``qorqut.composition.retired_storage``).

A store prepared while Content was selected records its tables in its target identity. With Content gone from the selection the
host composes a frozen description of its storage for a store that carries it. Telegram is a contract extension that declares only
``tables()`` now, so a store made while it was a host extension carries its frozen storage too (``telegram_predecessor`` builds
one); nothing contacts anything."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "telegram" / "code"))

from qorqut.bootstrap import agentic_migration, extension_tables as making
from qorqut.composition import retired_storage
from qorqut.composition.assembly import host_assembly, require_selected_storage
from qorqut.composition.extension_tables import history as recorded_history, recorded
from qorqut.extensions import Extension, ExtensionSet, NO_EXTENSIONS
from qorqut.instance_paths import InstancePaths
from qorqut.operations_history.catalog import catalog
from qorqut.service.changes import ChangeFeed
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.inventory import compile_target
from qorqut_operations.storage.specs import TableSpec
from qorqut_system import private_files
from qorqut_telegram.extension import Telegram

from telegram_predecessor import predecessor

from test_extension_tables import ROW, contributions, write_rows

# What each retired contribution was when it last shipped: the sha256 of its owner, statements, table specifications, immutable
# columns and required tables as canonical JSON, taken from the code that shipped them.
PINS = {"content": "062726292a6837ff9af4c18808fc1cd7895ddcf1a33797ec5f5a9c3d2d9925e0"}
TELEGRAM_PINS = {"telegram": "672169f607e1c9dc432c0d6020aa87406c0fc3ab10c3ca55a64edd5a0181d8c5",
                 "telegram-media": "8ceaa846afcac94bff9483a1154a9d75af7c3f73893e2808a331984015f694e1"}
TELEGRAM_TABLES = {"telegram_state", "telegram_updates", "telegram_messages", "telegram_outbox", "telegram_events",
                   "telegram_signoff_posts", "telegram_owner_inputs", "telegram_cleanup_jobs", "telegram_file_payloads"}
IDENTITY = "Existing database target identity does not match this composition"


def pin(contribution):
    payload = {"owner": contribution.owner, "schema": list(contribution.schema),
               "tables": {name: [list(spec.keys), spec.scope_column, spec.mutable, spec.revision_column]
                          for name, spec in sorted(contribution.tables.items())},
               "immutable": {name: sorted(fields) for name, fields in sorted(contribution.immutable_fields.items())},
               "required_tables": sorted(contribution.required_tables),
               "required_lifecycles": sorted(contribution.required_lifecycles), "validators": len(contribution.validators)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Stand(Extension):
    """A selected extension with only its id and the storage it returns."""

    def __init__(self, ext_id, storage):
        self.id, self._storage = ext_id, tuple(storage)

    def storage(self):
        return self._storage


def own(ext_id):
    """An extension with one table of its own, as another selected extension would have."""
    return Stand(ext_id, (StorageContribution(
        ext_id, {f"{ext_id}_items": TableSpec(("id",))},
        schema=(f"CREATE TABLE {ext_id}_items (id TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 1)",)),))


def retired(ext_id):
    """The extension as it was selected before its code was taken out: the frozen storage under its own id."""
    return Stand(ext_id, retired_storage.GROUPS[ext_id])


def telegram():
    """Today's Telegram, as a start selects it: it declares ``tables()`` and gives no storage of its own."""
    return Telegram()


OTHERS = ("alpha", "mail", "zeta")        # one sorts before content, one between content and telegram, one after telegram


def selection(*extensions):
    return ExtensionSet(extensions)


class FrozenTest(unittest.TestCase):
    def test_each_contribution_is_what_it_was_when_it_last_shipped(self):
        found = {item.owner: pin(item) for group in retired_storage.GROUPS.values() for item in group}
        self.assertEqual(found, {**PINS, **TELEGRAM_PINS})

    def test_content_and_telegram_are_retired(self):
        self.assertEqual({ext_id: [item.owner for item in group] for ext_id, group in retired_storage.GROUPS.items()},
                         {"content": ["content"], "telegram": ["telegram", "telegram-media"]})
        self.assertEqual(retired_storage.OWNERS, {"content", "telegram", "telegram-media"})
        self.assertEqual(retired_storage.MARKERS, {"content": "content_session_invocations", "telegram": "telegram_state"})
        self.assertEqual(retired_storage.adoption("telegram"), "python -m qorqut.migration.telegram_tables")
        self.assertIsNone(retired_storage.adoption("content"))

    def test_the_frozen_telegram_is_byte_equal_to_the_storage_telegram_declares_today(self):
        # The frozen statements, specifications and immutable columns are what the tables of older stores were made with;
        # Telegram's own storage today declares the same bytes, so the copy is not an older shape of them.
        from qorqut_telegram import media_schema, schema
        today = (schema.storage_contribution(), media_schema.storage_contribution())
        for frozen, declared in zip(retired_storage.GROUPS["telegram"], today):
            self.assertEqual(tuple(frozen.schema), tuple(declared.schema))
            self.assertEqual(frozen.tables, declared.tables)
            self.assertEqual(frozen.immutable_fields, declared.immutable_fields)
            self.assertEqual(frozen.required_tables, declared.required_tables)

    def test_telegram_has_the_same_storage_and_content_one_table_with_two_indexes_and_a_trigger(self):
        # The extension gives no storage of its own any more; an installed Telegram has the storage that its modules
        # declare today.
        from qorqut_telegram import media_schema, schema
        storage = (schema.storage_contribution(), media_schema.storage_contribution())
        self.assertEqual({item.owner: pin(item) for item in storage}, TELEGRAM_PINS)
        tables = {name for item in storage for name in item.tables}
        self.assertEqual(tables, TELEGRAM_TABLES)
        (content,) = retired_storage.GROUPS["content"]
        made = [re.match(r"CREATE (?:UNIQUE )?(TABLE|INDEX|TRIGGER) (\w+)", statement).groups() for statement in content.schema]
        self.assertEqual(made, [("TABLE", "content_session_invocations"), ("INDEX", "content_invocations_recovery"),
                                ("TRIGGER", "content_invocations_identity_immutable"),
                                ("INDEX", "inbox_content_source_revision")])
        self.assertEqual(content.required_tables, {"principals", "projects"})

    def test_the_frozen_description_cannot_be_changed_by_a_caller(self):
        with self.assertRaises(TypeError):
            retired_storage.GROUPS["content"] = ()
        with self.assertRaises(TypeError):
            retired_storage.MARKERS["content"] = "other"


class Case(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name).resolve()
        self.path = self.folder / "operations.sqlite3"

    def made(self, extensions, *, tables=()):
        """A new store made by the composition of ``extensions``."""
        Database(self.path, assembly=host_assembly(ChangeFeed(), extensions, tables=tables)).initialize_target().close()

    def opened(self, extensions):
        """What the service does: compose what the store records with the selection, then open and check the storage."""
        tables = recorded(self.path)
        database = Database(self.path, assembly=host_assembly(ChangeFeed(), extensions, tables=tables)).open_existing()
        require_selected_storage(database.assembly, extensions, tables=tables)
        return database

    def owners(self, assembly):
        return [owner for owner, _ in assembly.schema]


class OpenTest(Case):
    def test_a_store_with_content_and_telegram_opens_with_telegram_selected(self):
        old = selection(*(own(item) for item in OTHERS), retired("content"), predecessor())
        new = selection(*(own(item) for item in OTHERS), telegram())
        self.made(old)
        with self.assertRaises(DomainError) as refused:          # the refusal this removes
            Database(self.path, assembly=host_assembly(ChangeFeed(), new)).open_existing()
        self.assertEqual(refused.exception.message, IDENTITY)
        database = self.opened(new)
        self.assertEqual(database.assembly.target, host_assembly(ChangeFeed(), old).target)

    def test_their_storage_stands_in_the_place_their_ids_gave_it_among_the_selected_extensions(self):
        self.made(selection(*(own(item) for item in OTHERS), retired("content"), predecessor()))
        database = self.opened(selection(*(own(item) for item in OTHERS), telegram()))
        names = [owner for owner in self.owners(database.assembly)
                 if owner in {*OTHERS, *retired_storage.OWNERS, "telegram", "telegram-media"}]
        self.assertEqual(names, ["alpha", "content", "mail", "telegram", "telegram-media", "zeta"])

    def test_content_alone_opens_without_any_selection(self):
        self.made(selection(retired("content")))
        self.assertIsNotNone(self.opened(NO_EXTENSIONS))

    def test_a_store_with_content_alone_composes_its_frozen_storage(self):
        self.made(selection(own("alpha"), retired("content")))
        database = self.opened(selection(own("alpha")))
        self.assertEqual({owner for owner in self.owners(database.assembly)} & retired_storage.OWNERS, {"content"})

    def test_a_store_with_telegram_opens_without_telegram_selected_from_its_frozen_storage(self):
        self.made(selection(own("alpha"), predecessor()))
        database = self.opened(selection(own("alpha")))
        self.assertTrue({"telegram", "telegram-media"} <= set(self.owners(database.assembly)))
        again = self.opened(selection(own("alpha"), telegram()))
        self.assertEqual(self.owners(again.assembly).count("telegram"), 1)

    def test_a_store_that_never_had_them_opens_as_it_did_and_composes_none_of_it(self):
        new = selection(*(own(item) for item in OTHERS))
        self.made(new)
        self.assertEqual(recorded(self.path), ())
        database = self.opened(new)
        self.assertEqual(database.assembly.target, host_assembly(ChangeFeed(), new).target)
        self.assertFalse(set(self.owners(database.assembly)) & retired_storage.OWNERS)
        self.path = self.folder / "plain.sqlite3"
        self.made(NO_EXTENSIONS)
        self.assertEqual(self.opened(NO_EXTENSIONS).assembly.target, host_assembly(ChangeFeed()).target)

    def test_a_store_that_differs_in_another_extension_is_still_refused(self):
        self.made(selection(*(own(item) for item in OTHERS), retired("content"), predecessor()))
        with self.assertRaises(DomainError) as refused:
            self.opened(selection(own("alpha"), own("zeta"), telegram()))  # "mail" is missing
        self.assertEqual(refused.exception.message, IDENTITY)

    def test_a_store_made_for_another_selection_without_them_is_still_refused_when_they_are_not_in_it(self):
        self.made(selection(own("alpha")))
        with self.assertRaises(DomainError) as refused:
            self.opened(selection(own("alpha"), own("mail")))
        self.assertEqual(refused.exception.message, IDENTITY)

    def test_a_telegram_selected_again_gives_its_own_storage_and_it_is_not_composed_twice(self):
        self.made(selection(retired("content"), predecessor()))
        again = selection(predecessor())
        database = self.opened(again)
        self.assertEqual(self.owners(database.assembly).count("telegram"), 1)
        self.assertEqual(self.owners(database.assembly).count("content"), 1)

    def test_opening_writes_nothing_and_keeps_every_object_and_row(self):
        self.made(selection(own("alpha"), retired("content"), predecessor()))
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("INSERT INTO telegram_events (producer_id, event_key, state, content_hash, first_seen_at, "
                               "last_changed_at, created_at, updated_at) VALUES ('p', 'k', 'firing', ?, 't', 't', 't', 't')",
                               ("0" * 64,))
            connection.commit()
            before = sorted(connection.execute("SELECT type, name, sql FROM sqlite_master").fetchall())
        digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.opened(selection(own("alpha"), telegram())).close()
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), digest)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(sorted(connection.execute("SELECT type, name, sql FROM sqlite_master").fetchall()), before)
            self.assertEqual(connection.execute("SELECT count(*) FROM telegram_events").fetchone(), (1,))
        self.assertTrue(TELEGRAM_TABLES <= {name for kind, name, _ in before if kind == "table"})

    def test_a_store_with_the_record_of_extension_tables_gives_the_retired_storage_before_the_record(self):
        old = selection(own("alpha"), retired("content"), predecessor())
        self.made(old, tables=contributions())
        write_rows(self.path, (ROW,))
        gave = recorded(self.path)
        self.assertEqual([item.owner for item in gave],
                         ["content", "telegram", "telegram-media", "extensiontables", "extension.tablenote"])
        database = self.opened(selection(own("alpha"), telegram()))
        self.assertEqual(self.owners(database.assembly)[-5:], ["content", "telegram", "telegram-media", "extensiontables",
                                                               "extension.tablenote"])
        # Only the recorded tables are classified as recorded ones; the retired storage is classified by its own.
        (classified,) = recorded_history(database.assembly)
        self.assertEqual({item.table for item in classified.classifications}, {"extensiontables", "tablenote_items"})

    def test_a_store_without_the_record_that_carries_them_is_read_with_one_query(self):
        self.made(selection(retired("content"), predecessor()))
        statements = []
        with closing(sqlite3.connect(self.path)) as connection:
            connection.set_trace_callback(statements.append)
            gave = recorded(connection)
        self.assertEqual([item.owner for item in gave], ["content", "telegram", "telegram-media"])
        self.assertEqual(len(statements), 1)


class TablesTransitionTest(Case):
    """Making the tables of an extension of its own in a store that carries the retired storage but has no record yet."""

    def setUp(self):
        super().setUp()
        root = self.folder / "instance"
        private_files.make_private_directory(root, parents=True)
        (root / "operations" / ".runtime").mkdir(parents=True, mode=0o700)
        components = {name: self.folder / name for name in ("app", "dashboard")}
        for path in components.values():
            path.mkdir()
        self.paths = InstancePaths(root, components)
        self.path = self.paths.database
        self.made(selection(own("alpha"), retired("content"), predecessor()))

    def test_the_record_table_is_made_and_the_retired_storage_stays_composed(self):
        new = selection(own("alpha"), telegram())
        transition, _, _ = agentic_migration.tables_transition(new, recorded(self.path), (ROW,))
        (statements, *_) = transition.contributions
        self.assertTrue(any("CREATE TABLE extensiontables" in statement for statement in statements.schema))
        report = making.make_one(self.paths, new, "tablenote", ROW)
        self.assertTrue(report["applied"])
        gave = recorded(self.path)
        self.assertEqual([item.owner for item in gave],
                         ["content", "telegram", "telegram-media", "extensiontables", "extension.tablenote"])
        self.assertIsNotNone(self.opened(new))


class HistoryTest(Case):
    def test_content_and_the_frozen_telegram_tables_are_classified_and_not_exported(self):
        self.made(selection(own("alpha"), retired("content"), predecessor()))
        # The selection a start is left with: it refuses to make Telegram's frozen tables and unloads Telegram
        # (``test_telegram_history_composition``), so the frozen storage classifies them and Telegram gives none.
        chosen = selection(own("alpha"))
        database = self.opened(chosen)
        found = (*retired_storage.history(database.assembly, chosen.ids), *chosen.history())
        self.assertEqual([item.owner for item in found], ["content", "telegram"])
        classified = {item.owner: {entry.table for entry in item.classifications} for item in found}
        self.assertEqual(classified, {"content": {"content_session_invocations"}, "telegram": TELEGRAM_TABLES})
        for item in found:
            for entry in item.classifications:
                self.assertIn(entry.kind, ("technical_excluded", "private_excluded"))
        catalog(found)                                             # the catalog takes them

    def test_a_telegram_selected_again_gives_no_classification_of_its_own(self):
        # Its tables are recorded tables, which the store's record classifies itself; before their adoption the frozen
        # storage classifies them, and a selected extension is taken to give its own (``retired_storage.history``).
        self.assertEqual(telegram().history(), ())
        self.made(selection(retired("content"), predecessor()))
        database = self.opened(selection(telegram()))
        self.assertEqual([item.owner for item in retired_storage.history(database.assembly, ("telegram",))], ["content"])
        self.assertEqual([item.owner for item in retired_storage.history(database.assembly, ())],
                         ["content", "telegram"])
        self.path = self.folder / "plain.sqlite3"
        self.made(selection(own("alpha")))
        self.assertEqual(retired_storage.history(self.opened(selection(own("alpha"))).assembly, ("alpha",)), ())

    def test_the_runtime_history_is_bound_with_them(self):
        from types import SimpleNamespace
        from unittest import mock
        from qorqut.operations_history import composition
        self.made(selection(own("alpha"), retired("content"), predecessor()))
        chosen = selection(own("alpha"))
        runtime = SimpleNamespace(database=SimpleNamespace(assembly=self.opened(chosen).assembly), paths=None, selection=chosen,
                                  changes=SimpleNamespace(add_commit_listener=lambda listener: None))
        with mock.patch.object(composition, "history_for", return_value=SimpleNamespace(snapshot=lambda: None)) as bound:
            composition.bind(runtime)
        self.assertEqual([item.owner for item in bound.call_args.args[2]], ["content", "telegram"])

    def test_the_tables_classified_are_the_tables_the_frozen_statements_create(self):
        (found,) = retired_storage.history(host_assembly(ChangeFeed(), selection(retired("content"))), ())
        created = {name for kind, name in compile_target(host_assembly(
            ChangeFeed(), selection(retired("content")))).objects if kind == "table"} - {
            name for kind, name in compile_target(host_assembly(ChangeFeed())).objects if kind == "table"}
        self.assertEqual({entry.table for entry in found.classifications}, created)


if __name__ == "__main__":
    unittest.main()
