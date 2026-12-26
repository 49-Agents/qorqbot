"""Built-in bundles are checked before being placed in an app's extension folders."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from qorqut import extension_registry as registry
from qorqut.bootstrap import extension_bundle as reading
from qorqut.instance_paths import InstancePaths

CODE = Path(__file__).resolve().parents[3]
DISTRIBUTION = CODE / "tools" / "distribution"
TREG = CODE / "extensions" / "treg"
sys.path.insert(0, str(CODE / "app" / "tests"))
from test_extension_deps import make_wheel  # noqa: E402


def tool(name):
    spec = importlib.util.spec_from_file_location(name, DISTRIBUTION / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PlacementTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name).resolve()
        builder = tool("extension_bundle")
        cls.any_bundle = cls.root / "treg-1.0.0-any.tar.gz"
        builder.build_folder(TREG, "any", cls.any_bundle)

        source = cls.root / "source" / "treg"
        shutil.copytree(TREG, source)
        project = source / "code" / "pyproject.toml"
        project.write_text(project.read_text().replace('"qorqut-core==1.3.0.dev0"]',
                                                       '"qorqut-core==1.3.0.dev0", "qorqbot-plat==2.0"]'))
        (source / "code" / "constraints.txt").write_text("qorqbot-plat==2.0\n")
        wheel = make_wheel(cls.root, name="qorqbot-plat", version="2.0",
                           tag="cp312-cp312-manylinux_2_17_x86_64",
                           files={"qorqbot_plat/__init__.py": b"VALUE = 1\n"})
        cls.linux_bundle = cls.root / "treg-1.0.0-linux-x86_64.tar.gz"
        builder.build_folder(source, "linux-x86_64", cls.linux_bundle, [wheel])
        network = cls.root / "network-source" / "network"
        shutil.copytree(CODE / "app" / "tests" / "fixtures" / "extension-contract" / "network", network)
        manifest = network / "extension.yaml"
        manifest.write_text(manifest.read_text().replace("delivery: downloadable", "delivery: built-in"))
        cls.network_bundle = cls.root / "network-1.0.0-any.tar.gz"
        builder.build_folder(network, "any", cls.network_bundle)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.release = self.work / "release"
        self.release.mkdir()
        self.app = self.work / "source" / "qorqut-code" / "app"
        self.app.mkdir(parents=True)
        self.target = self.app.parent / "extensions"
        self.target.mkdir()
        (self.target / "kept.txt").write_text("kept\n")
        self.listing = self.release / "builtin-bundles.json"
        self.any_entry = self.entry(self.any_bundle, "any")
        self.write([self.any_entry])

    def entry(self, source, platform, ext_id="treg"):
        target = self.release / source.name
        shutil.copyfile(source, target)
        return {"id": ext_id, "version": "1.0.0", "platform": platform, "file": target.name,
                "sha256": reading.checksum(target), "size": target.stat().st_size,
                "requires": {"qorqbot": ">=1.7.0", "extensions": []}}

    def write(self, entries):
        self.listing.write_text(json.dumps({"format": 1, "app_version": "1.7.0", "bundles": entries}))

    def snapshot(self):
        root = self.app.parent
        return sorted((path.relative_to(root).as_posix(), path.read_bytes() if path.is_file() else None)
                      for path in root.rglob("*"))

    def place(self, platform="linux-x86_64", app_version="1.7.0"):
        return tool("builtin_bundles").place(self.listing, self.target, platform=platform, app_version=app_version)

    def refused(self, platform="linux-x86_64", app_version="1.7.0"):
        before = self.snapshot()
        with self.assertRaises(ValueError) as error:
            self.place(platform, app_version)
        self.assertTrue(str(error.exception))
        self.assertNotIn("\n", str(error.exception))
        self.assertEqual(self.snapshot(), before)

    def test_places_treg_once_and_the_app_discovers_it_as_builtin(self):
        self.place()
        paths = InstancePaths(self.work / "instance", {"app": self.app})
        found = registry.discover(paths, app_version="1.7.0", platform="linux")
        self.assertEqual([(item.id, item.delivery, item.fine) for item in found], [("treg", "built-in", True)])
        with tarfile.open(self.release / self.any_entry["file"], "r:gz") as archive:
            header = json.load(archive.extractfile(reading.HEADER))
        actual = {f"treg/{path.relative_to(self.target / 'treg').as_posix()}"
                  for path in (self.target / "treg").rglob("*") if path.is_file()}
        self.assertEqual(actual, set(header["files"]))

    def test_platform_specific_bundle_wins_over_any(self):
        linux = self.entry(self.linux_bundle, "linux-x86_64")
        self.write([self.any_entry, linux])
        self.place()
        self.assertTrue((self.target / "treg" / "deps").is_dir())

    def test_a_missing_app_version_does_not_compare_compatibility(self):
        self.place(app_version=None)
        self.assertTrue((self.target / "treg").is_dir())

    def test_wrong_size_is_refused(self):
        entry = copy.deepcopy(self.any_entry)
        entry["size"] += 1
        self.write([entry])
        self.refused()

    def test_wrong_checksum_is_refused(self):
        entry = copy.deepcopy(self.any_entry)
        entry["sha256"] = "0" * 64
        self.write([entry])
        self.refused()

    def test_header_id_that_differs_from_the_listing_is_refused(self):
        entry = copy.deepcopy(self.any_entry)
        entry["id"] = "other"
        self.write([entry])
        self.refused()

    def test_wrong_platform_is_refused(self):
        linux = self.entry(self.linux_bundle, "linux-x86_64")
        self.write([linux])
        self.refused(platform="mac-arm64")

    def test_two_fitting_bundles_for_one_id_are_refused(self):
        self.write([self.any_entry, copy.deepcopy(self.any_entry)])
        self.refused()

    def test_an_incompatible_app_version_is_refused(self):
        self.refused(app_version="1.6.9")

    def test_a_missing_required_builtin_is_refused(self):
        entry = copy.deepcopy(self.any_entry)
        entry["requires"]["extensions"] = ["helper"]
        self.write([entry])
        self.refused()

    def test_an_existing_destination_is_refused(self):
        (self.target / "treg").mkdir()
        (self.target / "treg" / "kept.txt").write_text("kept\n")
        self.refused()

    def test_a_missing_bundle_is_refused(self):
        (self.release / self.any_entry["file"]).unlink()
        self.refused()

    def test_a_bundle_that_fails_the_reader_is_refused(self):
        path = self.release / self.any_entry["file"]
        path.write_bytes(b"not a bundle")
        entry = copy.deepcopy(self.any_entry)
        entry.update(size=path.stat().st_size, sha256=reading.checksum(path))
        self.write([entry])
        self.refused()

    def test_a_failed_second_move_removes_the_first_and_any_partial_destination(self):
        network = self.entry(self.network_bundle, "any", "network")
        self.write([network, self.any_entry])
        rename, copytree = os.rename, shutil.copytree

        def fail_rename(source, destination, *args, **kwargs):
            if Path(destination) == self.target / "treg":
                raise OSError("move failed")
            return rename(source, destination, *args, **kwargs)

        def fail_copy(source, destination, *args, **kwargs):
            if Path(destination) == self.target / "treg":
                Path(destination).mkdir()
                (Path(destination) / "partial").write_text("partial")
                raise OSError("copy failed")
            return copytree(source, destination, *args, **kwargs)

        with mock.patch.object(os, "rename", side_effect=fail_rename), \
                mock.patch.object(shutil, "copytree", side_effect=fail_copy):
            self.refused()

    def test_the_command_refuses_with_status_one_and_a_sentence(self):
        (self.release / self.any_entry["file"]).unlink()
        before = self.snapshot()
        result = subprocess.run([sys.executable, str(DISTRIBUTION / "builtin_bundles.py"), str(self.listing),
                                 str(self.target), "--platform", "linux-x86_64", "--app-version", "1.7.0"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
