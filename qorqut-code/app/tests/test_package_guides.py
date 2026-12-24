"""The backup guide is in every package and the package's own guide leads to it, before Qorqbot runs."""
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import tarfile
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "distribution"))

import guides  # noqa: E402
import native_update  # noqa: E402
import windows_bundle  # noqa: E402


class PackageGuides(unittest.TestCase):
    def test_every_package_guide_names_the_place_of_the_backup_guide(self):
        for name in ("README.md", "MACOS.md", "WINDOWS.md"):
            text = guides.package_guide(name, "THE-PLACE")
            self.assertIn("The backup guide (THE-PLACE)", text, name)
            self.assertNotIn("BACKUP-AND-RESTORE.md", text, name)
            self.assertIn("./qorqbot restore --copy", text, name)
        self.assertIn('(THE-PLACE, part "If changes stay paused")', re.sub(r"\s+", " ", guides.package_guide("README.md", "THE-PLACE")))
        self.assertEqual(re.findall(r"\]\(", guides.backup_guide()), [])      # no link that leads nowhere in a package

    def test_the_updater_takes_the_linux_package_and_the_windows_zip_holds_the_guide(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "qorqbot-1.2.3-ubuntu24-x86_64.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                for name, body in (("runtime/PAYLOAD.json", json.dumps({"version": "1.2.3"})),
                                   ("runtime/BACKUP-AND-RESTORE.txt", guides.backup_guide())):
                    entry = tarfile.TarInfo("qorqbot/" + name)
                    entry.size = len(body.encode())
                    tar.addfile(entry, io.BytesIO(body.encode()))
            native_update.unpack(archive, Path(folder) / "stage")
            windows_bundle.build(archive, hashlib.sha256(archive.read_bytes()).hexdigest(), Path(folder) / "windows.zip")
            with zipfile.ZipFile(Path(folder) / "windows.zip") as package:
                self.assertEqual(package.read("BACKUP-AND-RESTORE.txt").decode(), guides.backup_guide())
                self.assertIn("The backup guide (BACKUP-AND-RESTORE.txt, beside this file)", package.read("README.txt").decode())


if __name__ == "__main__":
    unittest.main()
