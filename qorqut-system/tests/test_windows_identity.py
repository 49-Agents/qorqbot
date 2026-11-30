"""File identity on Windows: the live volume of the parent of an open folder.

The comparison itself is the same on every system and its tests run everywhere (``test_file_identity`` of the server
tests). What is Windows-only is how the parent is found: there is no call relative to an open folder, so it is taken
from the path the folder's own handle reports now.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import unittest

from qorqut_system import identity, private_files

import windows_helpers as helpers


@unittest.skipUnless(helpers.WINDOWS, "the parent is read from a folder's handle on Windows")
class ParentVolume(unittest.TestCase):
    def setUp(self):
        self.parent = Path(tempfile.mkdtemp(prefix="qorqut-identity-"))
        self.addCleanup(shutil.rmtree, self.parent, True)
        private_files.make_private_directory(self.parent)
        self.folder = private_files.open_folder(self.parent / "store", create=True)
        self.addCleanup(self.folder.close)

    def test_the_parent_volume_is_the_volume_of_the_folder_above_it(self):
        self.assertEqual(identity.fd_parent_volume(self.folder), os.stat(self.parent).st_dev)

    def test_a_folder_inside_a_folder_answers_the_volume_above_it(self):
        inner = private_files.open_child_folder(self.folder, "deep", create=True)
        self.addCleanup(inner.close)
        self.assertEqual(identity.fd_parent_volume(inner), os.stat(self.parent / "store").st_dev)

    def test_a_folder_a_link_points_at_answers_the_volume_above_the_target(self):
        elsewhere = self.parent / "elsewhere"
        private_files.make_private_directory(elsewhere)
        link = self.parent / "link"
        private_files.make_link(elsewhere, link, target_is_directory=True)
        through_link = private_files.open_folder(link, follow_link=True)
        self.addCleanup(through_link.close)
        self.assertEqual(identity.fd_parent_volume(through_link), os.stat(self.parent).st_dev)

    def test_a_folder_whose_name_now_holds_another_folder_answers_that_place(self):
        # Where the folder is now is what answers, as ``..`` through an open descriptor does on Unix: another folder
        # at the same name is another place, and the caller's identity comparison is what notices, not this call.
        self.folder.path.rename(self.parent / "moved")
        (self.parent / "store").mkdir()
        self.assertEqual(identity.fd_parent_volume(self.folder), os.stat(self.parent).st_dev)

    def test_a_folder_deleted_after_it_was_opened_is_refused(self):
        # Unix answers through the descriptor it still holds; Windows has only the path, which is gone: the one
        # difference this operation has on this system, and it is a refusal, not a wrong answer.
        self.folder.path.rmdir()
        with self.assertRaises(FileNotFoundError):
            identity.fd_parent_volume(self.folder)


if __name__ == "__main__":
    unittest.main()