"""The archive's path rule: an exact absolute path, named by the root of the system it belongs to.

The rule reads a Windows path on any host (the second half of the rule is a pure string rule), so the drive and
server-and-share form is covered by the same test on every system.
"""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from qorqut.native_archive._types import absolute_path
from qorqut_system import platform as system_platform


class OnThisSystem(unittest.TestCase):
    def test_a_real_absolute_path_is_accepted(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.assertEqual(absolute_path(str(root), "workspace"), str(root))
        self.assertEqual(absolute_path(root, "workspace"), str(root))
        self.assertEqual(absolute_path(str(root / "codex" / "agent"), "archive_root"), str(root / "codex" / "agent"))

    def test_what_is_not_an_exact_absolute_path_is_refused(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        refused = ["relative" + os.sep + "path",
                   str(root) + os.sep + os.sep + "name",        # an empty component
                   str(root) + os.sep + "." + os.sep + "name",  # this folder
                   str(root) + os.sep + ".." + os.sep + "name",  # the folder above
                   str(root) + os.sep,                          # a trailing separator
                   ""]
        for value in refused:
            with self.assertRaises(ValueError, msg=value):
                absolute_path(value, "workspace")


class WindowsRule(unittest.TestCase):
    """A Windows path is absolute through its drive or its server and share, as a Unix one is through its slash."""

    def setUp(self):
        from qorqut.native_archive._types import _windows_parts
        self.parts = _windows_parts

    def test_a_drive_or_a_server_and_share_names_the_root(self):
        self.assertEqual(self.parts(r"C:\Users\runneradmin\AppData\Local\Temp\tmpabc"),
                         ["Users", "runneradmin", "AppData", "Local", "Temp", "tmpabc"])
        self.assertEqual(self.parts("C:/Users/runneradmin/AppData"), ["Users", "runneradmin", "AppData"])
        self.assertEqual(self.parts(r"\\server\share\agent\codex"), ["agent", "codex"])
        self.assertEqual(self.parts(r"\\?\C:\agent\codex"), ["agent", "codex"])

    def test_what_windows_refuses_is_the_same_rule(self):
        """No root of its own, or a relative, empty or parent component: refused there as it is refused on Unix."""
        for value in ("C:", "C:" + "\\", r"\rooted", "C:relative", r"C:\a\\b", r"C:\a\.\b", r"C:\a\..\b",
                      "C:\\a\\", r"\\server\share", "\\\\server\\share\\"):
            parts = self.parts(value)
            self.assertTrue(parts == [] or any(part in {"", ".", ".."} for part in parts), value)


class SimulatedWindows(unittest.TestCase):
    """The call a Windows host makes, with the branch Windows takes (the rule reads strings only, so it runs here)."""

    def test_an_absolute_windows_path_is_accepted_and_what_is_unexact_is_refused(self):
        with mock.patch.object(system_platform, "family", return_value="windows"):
            self.assertEqual(absolute_path(r"C:\Users\runneradmin\AppData\Local\Temp\tmpabc", "workspace"),
                             r"C:\Users\runneradmin\AppData\Local\Temp\tmpabc")
            self.assertEqual(absolute_path(r"\\server\share\agent\codex", "archive_root"),
                             r"\\server\share\agent\codex")
            for value in ("C:", "C:\\", r"\rooted", "C:relative", r"C:\a\\b", r"C:\a\.\b", r"C:\a\..\b"):
                with self.assertRaises(ValueError, msg=value):
                    absolute_path(value, "workspace")


if __name__ == "__main__":
    unittest.main()