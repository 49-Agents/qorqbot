"""An old selection entry for the retired Google Calendar extension is read as the Google factory.

The old extension (``qorqut_google_calendar``) and the Google connection supply the same ``google`` connection type, and two
extensions supplying one connection type are refused at start; the old package is no longer in the runtime. An entry that
nothing carried over yet (a service started without the launcher, an update check before the launcher runs) is read as the
Google factory, so it never stops a start or an update check. The carry-over that takes such entries out of the selection is
tested in ``test_google_carry_over.py``.

    python3.12 -m unittest discover -s qorqut-code/app/tests -p 'test_google_calendar_migration.py'
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from qorqut_operations.contracts import DomainError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "distribution"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "google" / "code"))

from native_launch import GOOGLE_CALENDAR_FACTORY, GOOGLE_FACTORY, TREG_FACTORY  # noqa: E402

from qorqut.extensions import installed_selection, validate_entries  # noqa: E402
from qorqut.installation import extensions_configuration  # noqa: E402

OLD = {"factory": GOOGLE_CALENDAR_FACTORY, "config": {}}
NEW = {"factory": GOOGLE_FACTORY, "config": {}}
TREG = {"factory": TREG_FACTORY, "config": {}}


class RetiredFactoryTests(unittest.TestCase):
    """An old entry that nothing rewrote (a service started without the launcher, an update check before the launcher
    runs) is read as the ``google`` factory: it never stops a start or an update check."""

    def selected(self, entries):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "extensions.json"
            path.write_text(json.dumps({"extensions": entries}))
            return installed_selection(extensions_configuration(path))

    def add_treg_code(self):
        """Put the code folder of this checkout's treg extension on the import path until the test ends."""
        path = list(sys.path)
        modules = {name: module for name, module in sys.modules.items() if name.split(".")[0] == "qorqut_treg"}

        def restore():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_treg"]:
                del sys.modules[name]
            sys.modules.update(modules)
        self.addCleanup(restore)
        for name in modules:
            del sys.modules[name]
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "treg" / "code"))

    def test_an_old_entry_is_read_as_the_google_factory(self):
        self.add_treg_code()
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
