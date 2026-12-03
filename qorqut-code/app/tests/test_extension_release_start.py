"""The ``tablenote`` variant whose tables come from a module of its wheel (``TablesFromAWheelTest.variant``), released
by ``build_release`` with the wheel in the wheels folder, served over HTTP on this computer only (``127.0.0.1``, a port
the system picks), staged, applied at the next start, finished, and then started: the extension is ready and its table
holds the wheel's column.

``release`` and ``Server`` come from ``test_extension_release``; the case is the one of the staged tables tests. The
variant and its column are taken through the module, so that this file runs only its own start."""
import logging
import shutil
import unittest

from qorqut import extension_index
from qorqut.bootstrap import extension_change as change

import test_extension_tables_wheels as wheels

from test_extension_release import Server, release
from test_extension_tables_change import ChangeTablesCase


class DownloadStartTest(ChangeTablesCase):
    """The ``tablenote`` variant whose tables come from a module of its wheel, released and downloaded over HTTP."""

    variant = wheels.TablesFromAWheelTest.variant

    def setUp(self):
        super().setUp()
        self.served = self.paths.instance_root.parent / "served"
        shutil.rmtree(self.served, ignore_errors=True)
        self.served.mkdir()
        self.server = Server(self.served, self)
        self.base = f"http://127.0.0.1:{self.server.port}/release"

    def test_a_bundle_downloaded_over_http_installs_the_table_of_its_wheel(self):
        folder, _ = self.variant()
        written = release.build_release([folder], self.release / "wheels", "1.7.0", self.base,
                                        self.served / "release")
        entry, chosen = extension_index.load(written["index"]).entry_for("tablenote", "linux-x86_64")
        outcome = change.stage(self.paths, entry, chosen, restart=lambda reason: True)
        self.assertTrue(outcome.staged, outcome.note)
        with self.assertLogs("qorqut.bootstrap.extension_tables", logging.WARNING):
            self.assertEqual(self.apply(), {"state": "done", "note": None})
        self.finish()
        made = self.store("SELECT sql FROM sqlite_master WHERE name = 'tablenote_items'")[0][0]
        self.assertIn(wheels.COLUMN, made)
        runtime = self.start()
        self.assertEqual(self.entry(runtime, "tablenote")["status"], "ready")
        self.assertEqual(self.count(runtime), 0)
        self.assertEqual(self.server.lines, ["GET /release/tablenote-1.0.0-any.tar.gz"])


if __name__ == "__main__":
    unittest.main()