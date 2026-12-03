"""A folder and a file are closed the way each of them is closed.

Two places walk a tree and hold an opened directory and an opened file at once. The layer's
folder has its own ``close``; a file is still a number and is closed with ``os.close``. These
two tests reach both halves of that walk on every platform the suite runs on, so a mixed-up
close cannot come back unnoticed.
"""
from __future__ import annotations

import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path

from qorqut.agentic import layout_inspection
from qorqut_operations.history_exports._capture import REGULAR, Capture
from qorqut_system import private_files


class GitThatWritesBlobs:
    """The one thing the capture asks of Git: store these bytes and give back the blob ID."""

    def __init__(self):
        self.blobs = []

    def write_blob(self, stdin):
        data = stdin.read()
        self.blobs.append(data)
        return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class WalkTest(unittest.TestCase):

    def setUp(self):
        # Resolved: a temporary folder under /var is a link to /private/var on Mac, and the walk
        # refuses a linked component, as it should.
        self.area = Path(tempfile.mkdtemp(prefix="qorqut-kinds-")).resolve()
        self.addCleanup(shutil.rmtree, self.area, True)

    def test_a_history_capture_reads_and_stores_one_regular_file(self):
        content = b"# a note\n"
        package = self.area / "packages" / "demo"
        package.mkdir(parents=True)
        (package / "note.md").write_bytes(content)
        git = GitThatWritesBlobs()
        capture = Capture(git, {}, {})
        folder = private_files.open_folder(str(self.area))
        try:
            capture.scan_area(folder, ("packages", "demo"))
        finally:
            folder.close()

        entries = capture.finish()

        self.assertEqual(entries, {"packages/demo/note.md": (REGULAR, hashlib.sha1(
            b"blob %d\0" % len(content) + content).hexdigest())})
        self.assertEqual(git.blobs, [content], "The unchanged file was not stored through Git")
        self.assertEqual(capture.incomplete, [])

    def test_a_legacy_tree_reads_a_folder_and_a_file_below_one_root(self):
        package = self.area / "packages"
        (package / "sub").mkdir(parents=True)
        (package / "plain.py").write_bytes(b"print('one')\n")
        (package / "sub" / "inner.txt").write_bytes(b"two\n")

        files, conflicts = layout_inspection.read_legacy_tree(str(self.area))

        self.assertEqual(conflicts, [])
        self.assertEqual(sorted(files), ["packages/plain.py", "packages/sub/inner.txt"])
        self.assertEqual(files["packages/sub/inner.txt"], b"two\n")


if __name__ == "__main__":
    unittest.main()