"""An installation that selected the retired Google Calendar extension starts, after an update, with the ``google`` extension.

The old extension (``qorqut_google_calendar``) and the new one supply the same ``google`` connection type, and two extensions
supplying one connection type are refused at start; the old package is no longer in the runtime. The launcher therefore
rewrites an old selection file once, in place, before the service starts (``select_google``), and the update's bundled list no
longer names the old factory for the release's name rules.

    python3.12 -m unittest discover -s qorqut-code/app/tests -p 'test_google_calendar_migration.py'
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from qorqut_operations.contracts import DomainError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "distribution"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "google"))

from native_launch import BUNDLED_FACTORIES, GOOGLE_CALENDAR_FACTORY, GOOGLE_FACTORY, TREG_FACTORY, select_google  # noqa: E402

from qorqut.extensions import installed_selection, validate_entries  # noqa: E402
from qorqut.installation import extensions_configuration  # noqa: E402

OLD = {"factory": GOOGLE_CALENDAR_FACTORY, "config": {}}
NEW = {"factory": GOOGLE_FACTORY, "config": {}}
TREG = {"factory": TREG_FACTORY, "config": {}}


class SelectionMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "runtime").mkdir()
        (self.root / "instance/config").mkdir(parents=True)
        self.config = self.root / "instance/config/extensions.json"

    def install(self, extensions, *, selection=None):
        (self.root / "runtime/PREPARATION-RECEIPT.json").write_text(json.dumps({"selection": selection or {"google": True, "treg": True}}))
        self.config.write_text(json.dumps({"extensions": extensions}))

    def selected(self):
        return json.loads(self.config.read_text())["extensions"]

    def test_the_old_factory_is_no_longer_bundled_and_the_new_one_is(self):
        self.assertNotIn(GOOGLE_CALENDAR_FACTORY, BUNDLED_FACTORIES)
        self.assertIn(GOOGLE_FACTORY, BUNDLED_FACTORIES)

    def test_an_old_selection_file_starts_with_the_google_extension_in_the_old_entrys_place(self):
        self.install([OLD, TREG])
        self.assertTrue(select_google(self.root))
        self.assertEqual(self.selected(), [NEW, TREG])
        self.assertFalse(select_google(self.root))                    # once: the second start changes nothing
        self.assertEqual(self.selected(), [NEW, TREG])

    def test_the_rewritten_file_loads_with_exactly_one_google_extension(self):
        self.install([OLD, TREG])
        select_google(self.root)
        selection = installed_selection(extensions_configuration(self.config))
        self.assertEqual([extension.id for extension in selection.extensions].count("google"), 1)
        self.assertEqual(list(selection.calendar_providers), ["google"])

    def test_an_installation_with_both_entries_ends_with_one_in_the_first_ones_place(self):
        for entries, expected in (([OLD, TREG, NEW], [NEW, TREG]), ([NEW, TREG, OLD], [NEW, TREG]), ([OLD, OLD, NEW], [NEW])):
            self.install(entries)
            select_google(self.root)
            self.assertEqual(self.selected(), expected)

    def test_a_selection_without_the_old_entry_gets_google_once_and_keeps_the_rest(self):
        self.install([TREG])
        self.assertTrue(select_google(self.root))
        self.assertEqual(self.selected(), [TREG, NEW])
        self.assertFalse(select_google(self.root))
        self.install([NEW, TREG])
        self.assertFalse(select_google(self.root))
        self.assertEqual(self.selected(), [NEW, TREG])

    def test_other_entries_keep_their_own_configuration(self):
        own = {"factory": "qorqut_other.extension:create", "config": {"key": "value"}}
        self.install([own, OLD])
        select_google(self.root)
        self.assertEqual(self.selected(), [own, NEW])

    def test_a_runtime_without_the_google_wheel_changes_nothing(self):
        self.install([OLD], selection={"treg": True})
        self.assertFalse(select_google(self.root))
        self.assertEqual(self.selected(), [OLD])
        (self.root / "runtime/PREPARATION-RECEIPT.json").unlink()
        self.assertFalse(select_google(self.root))
        self.assertEqual(self.selected(), [OLD])


class RetiredFactoryTests(unittest.TestCase):
    """An old entry that nothing rewrote (a service started without the launcher, an update check before the launcher
    runs) is read as the ``google`` factory: it never stops a start or an update check."""

    def selected(self, entries):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "extensions.json"
            path.write_text(json.dumps({"extensions": entries}))
            return installed_selection(extensions_configuration(path))

    def test_an_old_entry_is_read_as_the_google_factory(self):
        self.assertEqual(validate_entries([OLD]), (("qorqut_google.extension", "create", {}),))
        selection = self.selected([OLD, TREG])
        self.assertEqual([extension.id for extension in selection.extensions].count("google"), 1)
        self.assertEqual(list(selection.calendar_providers), ["google"])

    def test_an_old_entry_beside_the_new_one_or_another_old_one_is_dropped_not_refused(self):
        for entries in ([OLD, NEW], [NEW, OLD], [OLD, OLD], [OLD, NEW, OLD]):
            with self.subTest(entries=entries):
                self.assertEqual(validate_entries(entries), (("qorqut_google.extension", "create", {}),))
        self.assertEqual([extension.id for extension in self.selected([NEW, OLD]).extensions].count("google"), 1)

    def test_two_new_entries_are_still_refused(self):
        with self.assertRaises(DomainError):
            validate_entries([NEW, NEW])


if __name__ == "__main__":
    unittest.main()
