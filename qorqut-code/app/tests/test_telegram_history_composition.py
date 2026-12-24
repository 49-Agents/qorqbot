"""The history catalog of a store that carries Telegram's nine tables, composed as the service composes it.

Telegram declares no ``history()`` of its own, and it must not need one: its nine tables are recorded extension tables, which
the store's record classifies and keeps out of the export, and a store made while Telegram was a host extension carries them
as frozen storage, which the retired storage classifies. Either way each ``telegram_`` table is classified exactly once and
none is exported, so the history composition accepts it in every state a store can be in:

- a fresh store, its tables made at a start (the record classifies them);
- a store of the old-format Telegram after the offline adoption (the record classifies them);
- the predecessor store before the adoption (the start refuses to make them and unloads Telegram, and the frozen storage
  classifies them).

Nothing is contacted: the tables are made and adopted in a synthetic instance, and the runtime is a stand-in.
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "telegram" / "code"))

from qorqut.bootstrap import extension_tables as making
from qorqut.composition import retired_storage
from qorqut.composition.assembly import host_assembly
from qorqut.composition.extension_tables import judge, recorded
from qorqut.extension_registry import Loaded
from qorqut.extensions import NO_EXTENSIONS, ExtensionSet
from qorqut.instance_paths import InstancePaths
from qorqut.migration import telegram_tables
from qorqut.operations_history import composition
from qorqut.operations_history.catalog import catalog
from qorqut.service.changes import ChangeFeed
from qorqut_operations.history_exports import PRIVATE_EXCLUDED
from qorqut_operations.storage.database import Database
from qorqut_system import private_files
from qorqut_telegram.extension import Telegram
from qorqut_telegram.tables import VERSION, contribution

from telegram_predecessor import predecessor

TABLES = {"telegram_state", "telegram_updates", "telegram_messages", "telegram_outbox", "telegram_events",
          "telegram_signoff_posts", "telegram_owner_inputs", "telegram_cleanup_jobs", "telegram_file_payloads"}
# The contribution owner that classifies the nine tables in the composition of the history catalog: the record when the
# tables are recorded, the frozen storage of the retired extension while they are not.
RECORD, FROZEN = "host.extension_tables", "telegram"


def selection(*extensions):
    return ExtensionSet(extensions)


class Case(unittest.TestCase):
    """A synthetic instance whose store is made by ``made``."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        private_files.make_private_directory(self.root / "instance", parents=True)
        (self.root / "instance" / "operations" / ".runtime").mkdir(parents=True, mode=0o700)
        self.paths = InstancePaths(self.root / "instance", {})

    def made(self, extensions):
        """A new store made by the composition of ``extensions``."""
        Database(self.paths.database, assembly=host_assembly(ChangeFeed(), extensions)).initialize_target().close()

    def predecessor(self):
        """A new store made while Telegram was a host extension: its nine tables as frozen storage."""
        self.made(selection(predecessor()))
        self.assertEqual([item.owner for item in recorded(self.paths.database)], ["telegram", "telegram-media"])

    def start(self, configured):
        """What a start makes of Telegram's declaration, as ``build_runtime`` makes it: the declaration is judged
        against the store's record, its tables are made, and an extension whose tables could not be made is unloaded
        (``bootstrap.extension_tables.make``, ``extension_registry.unload``). Answers the selection the start is left with
        and the notes of the extensions it refused."""
        verdict, row = judge("telegram", VERSION, (contribution(),), recorded(self.paths.database))
        self.assertIn(verdict, ("same", "adds"))
        loaded = {"telegram": Loaded(Telegram(), (), self.root / "app", tables=row)}
        notes = making.make(self.paths, configured, loaded)
        return selection(*(extension for extension in configured.extensions if extension.id not in notes)), notes

    def bound(self, chosen):
        """The history catalog the service composes for ``chosen`` over this store: the real ``bind()``, whose
        ``history_for`` runs and whose contributions are returned composed. A table named by two contributions raises
        here, as it does at a service start."""
        assembly = host_assembly(ChangeFeed(), chosen, tables=recorded(self.paths.database))
        runtime = SimpleNamespace(database=SimpleNamespace(assembly=assembly), paths=self.paths, selection=chosen,
                                  changes=SimpleNamespace(add_commit_listener=lambda listener: None))
        with mock.patch.object(composition, "history_for", wraps=composition.history_for) as bound:
            composition.bind(runtime)
        self.assertIsNotNone(runtime.history)
        return catalog(bound.call_args.args[2])

    def assert_classified_once(self, built, owner):
        """Every table of Telegram's is classified exactly once, by ``owner``, as private, and none is exported."""
        classified = {name: item for name, (_, item) in built.classifications.items() if name in TABLES}
        self.assertEqual(set(classified), TABLES)
        self.assertEqual({table_owner for name, (table_owner, _) in built.classifications.items()
                          if name in TABLES}, {owner})
        self.assertEqual({item.kind for item in classified.values()}, {PRIVATE_EXCLUDED})
        self.assertEqual(set(built.exports) & TABLES, set())


class FreshStoreTest(Case):
    """A new installation: Telegram is selected, and its tables are made by the first start."""

    def test_the_start_makes_the_tables_and_keeps_telegram_selected(self):
        self.made(NO_EXTENSIONS)
        chosen, notes = self.start(selection(Telegram()))
        self.assertEqual(notes, {})
        self.assertEqual(chosen.ids, ("telegram",))
        (row,) = recorded(self.paths.database)[1:]
        self.assertEqual(row.owner, "extension.telegram")

    def test_the_history_catalog_composes_and_the_record_classifies_every_table_once(self):
        self.made(NO_EXTENSIONS)
        chosen, _ = self.start(selection(Telegram()))
        built = self.bound(chosen)                       # a table named twice is refused here
        self.assert_classified_once(built, RECORD)
        # Telegram gives no classification of its own to compose beside the record's.
        self.assertEqual(chosen.history(), ())


class AdoptedStoreTest(Case):
    """The store of the old-format Telegram after ``python -m qorqut.migration.telegram_tables apply``."""

    def test_the_adoption_records_the_tables_and_the_start_keeps_telegram_selected(self):
        self.predecessor()
        self.assertTrue(telegram_tables.apply(self.paths)["applied"])
        chosen, notes = self.start(selection(Telegram()))
        self.assertEqual(notes, {})
        self.assertEqual(chosen.ids, ("telegram",))
        self.assertEqual([item.owner for item in recorded(self.paths.database)], ["extensiontables", "extension.telegram"])

    def test_the_history_catalog_composes_and_the_record_classifies_every_table_once(self):
        self.predecessor()
        telegram_tables.apply(self.paths)
        chosen, _ = self.start(selection(Telegram()))
        built = self.bound(chosen)                       # a table named twice is refused here
        self.assert_classified_once(built, RECORD)
        # Telegram gives no classification of its own to compose beside the record's.
        self.assertEqual(chosen.history(), ())


class PredecessorStoreTest(Case):
    """The predecessor store before the adoption: its nine tables are the frozen storage of a retired extension."""

    def test_the_start_refuses_to_make_them_and_unloads_telegram(self):
        self.predecessor()
        chosen, notes = self.start(selection(Telegram()))
        # The store carries the frozen storage and its record names it yet: the start makes nothing and says so.
        self.assertEqual(set(notes), {"telegram"})
        self.assertIn("python -m qorqut.migration.telegram_tables", notes["telegram"])
        self.assertNotIn("telegram", chosen.ids)

    def test_the_history_catalog_composes_and_the_frozen_storage_classifies_every_table_once(self):
        self.predecessor()
        chosen, _ = self.start(selection(Telegram()))
        built = self.bound(chosen)
        self.assert_classified_once(built, FROZEN)
        self.assertEqual(set(built.tables) & TABLES, TABLES)

    def test_the_frozen_classification_is_the_one_the_retired_storage_gives(self):
        self.predecessor()
        chosen, _ = self.start(selection(Telegram()))
        assembly = host_assembly(ChangeFeed(), chosen, tables=recorded(self.paths.database))
        (found,) = retired_storage.history(assembly, chosen.ids)
        self.assertEqual(found.owner, FROZEN)
        self.assertEqual({item.table for item in found.classifications}, TABLES)


if __name__ == "__main__":
    unittest.main()