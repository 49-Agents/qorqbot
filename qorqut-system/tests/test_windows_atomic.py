"""Replacing one small file on Windows, while another program may hold it open.

These tests run on Windows only. Another program there may hold a file open for a moment, so the replacement is written
beside the file and renamed over it, with a few retries.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest

from qorqut_system import atomic, private_files

import windows_helpers as helpers


@unittest.skipUnless(helpers.WINDOWS, "a file may be held open on Windows")
class AtomicWrite(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="qorqut-atomic-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_the_content_is_replaced(self):
        path = self.root / "preferences.json"
        path.write_bytes(b"old")
        atomic.atomic_write(path, b'{"new": true}', mode=0o600)
        self.assertEqual(path.read_bytes(), b'{"new": true}')

    def test_an_owner_only_mode_makes_the_file_private(self):
        """0600 cannot be bits here: it is the private access list, set before the file is given its name."""
        path = self.root / "preferences.json"
        path.write_bytes(b"old")
        atomic.atomic_write(path, b"new", mode=0o600)
        self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(path)))

    def test_a_missing_folder_is_created(self):
        path = self.root / "a" / "b" / "preferences.json"
        atomic.atomic_write(path, b"x", mode=0o600)
        self.assertEqual(path.read_bytes(), b"x")

    def test_the_replacement_waits_for_a_file_another_program_holds(self):
        path = self.root / "preferences.json"
        path.write_bytes(b"old")
        holder = helpers.hold_open(path, 0.4)
        self.addCleanup(helpers.close_child, holder)
        atomic.atomic_write(path, b"new", mode=0o600)
        self.assertEqual(path.read_bytes(), b"new")

    def test_no_temporary_file_is_left_behind(self):
        path = self.root / "preferences.json"
        atomic.atomic_write(path, b"x", mode=0o600)
        self.assertEqual(sorted(entry.name for entry in self.root.iterdir()), ["preferences.json"])

    def test_no_temporary_file_is_left_behind_when_the_replacement_fails(self):
        path = self.root / "preferences.json"
        path.mkdir()
        with self.assertRaises(OSError):
            atomic.atomic_write(path, b"x", mode=0o600)
        self.assertEqual(sorted(entry.name for entry in self.root.iterdir()), ["preferences.json"])


if __name__ == "__main__":
    unittest.main()