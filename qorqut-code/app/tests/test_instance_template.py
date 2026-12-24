"""The prepared installation the tests copy (``instance_template``) has the same private folders whoever prepares it."""
import contextlib
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from qorqut.extensions import NO_EXTENSIONS

import instance_template

REPOSITORY = Path(__file__).resolve().parents[3]
RANDOM = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32,64}")


@contextlib.contextmanager
def umask(value):
    previous = os.umask(value)
    try:
        yield
    finally:
        os.umask(previous)


class Rights(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"], check=True, capture_output=True,
                                     text=True).stdout.strip()
        self.export = instance_template.shared_export(REPOSITORY, self.commit)

    def prepare(self, name, mask):
        with umask(mask), mock.patch.object(instance_template, "cache_root", return_value=self.root / name):
            return instance_template._template(REPOSITORY, self.commit, self.export, (), NO_EXTENSIONS, "Owner", ())

    def rights(self, template):
        """The rights of every folder; names made at random are left out of the comparison, as are Git's object folders."""
        instance, found = template / "instance", set()
        for folder, names, _ in os.walk(instance):
            if "objects" in names:
                names.remove("objects")
            found.add((RANDOM.sub("*", str(Path(folder).relative_to(instance))), stat.S_IMODE(os.stat(folder).st_mode)))
        return found

    def test_the_umask_of_the_caller_changes_nothing(self):
        private = self.rights(self.prepare("077", 0o077))
        self.assertIn(("operations", 0o700), private)
        for mask in (0o022, 0o002):
            with self.subTest(oct(mask)):
                self.assertEqual(self.rights(self.prepare(oct(mask), mask)), private)

    def test_a_kept_one_with_wrong_rights_is_made_again_and_a_good_one_is_not(self):
        with mock.patch.object(instance_template, "_seed", wraps=instance_template._seed) as seed:
            first = self.prepare("kept", 0o022)
            self.assertEqual(self.prepare("kept", 0o022), first)
            self.assertEqual(seed.call_count, 1)
            (first / "instance/operations").chmod(0o755)
            self.assertEqual(self.prepare("kept", 0o022), first)
            self.assertEqual(seed.call_count, 2)
        self.assertEqual(stat.S_IMODE((first / "instance/operations").stat().st_mode), 0o700)


if __name__ == "__main__":
    unittest.main()
