"""``make_private_folders``: every folder that it makes is private, and no other folder is changed."""
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from unittest import mock

from qorqut_system import private_files, private_files_windows


def mode(path):
    return oct(stat.S_IMODE(path.stat().st_mode))


class Folders(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)


@unittest.skipIf(os.name == "nt", "Windows keeps no mode bits")
class MadeFolders(Folders):
    def setUp(self):
        super().setUp()
        self.there = self.root / "there"
        self.there.mkdir()
        self.there.chmod(0o755)

    def test_only_the_folders_that_it_makes_get_rights(self):
        for mask in (0o022, 0o002, 0o277):
            with self.subTest(umask=oct(mask)):
                previous = os.umask(mask)
                try:
                    private_files.make_private_folders(self.there / f"{mask:o}/between/last")
                    private_files.make_private_folders(self.there)
                finally:
                    os.umask(previous)
                made = self.there / f"{mask:o}"
                for folder in (made, made / "between", made / "between/last"):
                    self.assertEqual(mode(folder), "0o700", folder.name)
                self.assertEqual(mode(self.there), "0o755")

    def test_a_folder_made_by_another_in_the_same_moment_is_no_error_and_is_not_changed(self):
        make = os.mkdir

        def other_first(path, *arguments):
            if Path(path).name == "shared":
                make(path)
                os.chmod(path, 0o755)
            make(path, *arguments)  # the real refusal of a name that is taken

        with mock.patch.object(os, "mkdir", other_first):
            private_files.make_private_folders(self.there / "shared/own")
        self.assertEqual(mode(self.there / "shared"), "0o755")
        self.assertEqual(mode(self.there / "shared/own"), "0o700")

    def test_a_link_in_the_path_above_is_followed(self):
        link = self.root / "link"
        link.symlink_to(self.there, target_is_directory=True)
        private_files.make_private_folders(link / "below/last")
        self.assertEqual(mode(self.there / "below/last"), "0o700")
        self.assertTrue(link.is_symlink())
        self.assertEqual(mode(self.there), "0o755")

    def test_a_file_in_the_way_is_refused(self):
        (self.there / "file").write_bytes(b"")
        for path in (self.there / "file", self.there / "file/below"):
            with self.subTest(path=path.name), self.assertRaises(OSError):
                private_files.make_private_folders(path)


class SimulatedWindows(Folders):
    """A simulation: the Windows function runs here with its system calls replaced. Nothing is shown on Windows."""

    def test_simulated_only_the_folders_that_it_makes_get_rules(self):
        (self.root / "there").mkdir()
        with mock.patch.object(private_files_windows, "_native", str), \
                mock.patch.object(private_files_windows, "_user_sid", lambda: "S-1-5-21-1"), \
                mock.patch.object(private_files_windows, "_apply_dacl") as apply:
            private_files_windows.make_private_folders(self.root / "there/between/last")
            private_files_windows.make_private_folders(self.root / "there")
        self.assertEqual([call.args[0] for call in apply.call_args_list],
                         [self.root / "there/between", self.root / "there/between/last"])


if __name__ == "__main__":
    unittest.main()
