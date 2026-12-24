"""The WhatsApp helper reaches a download through the extension's folder, not through a wheel.

``prepare-local.py --with-whatsapp WHEEL`` checks the wheel the helper build made, unpacks its helper, build record and
notices into the source copy beside the extension's code, seals the copy's source manifest for them and installs nothing.
``extensions/whatsapp/tools/build.py`` stages the folder's ``code/`` part with the licence files its project names.

    python3.12 -m unittest discover -s tools/tests -p 'test_whatsapp_helper_packaging.py' -v
"""
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
import zipfile

TOOLS = Path(__file__).resolve().parents[1]
REPOSITORY = TOOLS.parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prepare = load("prepare_local", TOOLS / "prepare-local.py")
FOLDER = "qorqut-code/extensions/whatsapp"
CODE = FOLDER + "/code"
PACKAGE_FILES = {"qorqut_whatsapp/__init__.py": b"", "qorqut_whatsapp/extension.py": b"def create(config):\n    return None\n",
                 "qorqut_whatsapp/index.json": b"{}\n", "qorqut_whatsapp/assets/whatsapp.js": b"// card\n"}
HELPER = b"\x7fELF fake helper program"
BUILT = {"qorqut_whatsapp/bin/whatsapp-personal": HELPER,
         "qorqut_whatsapp/build.json": b'{"platform": "linux_x86_64"}\n',
         "qorqut_whatsapp/third_party/GO-LICENSE": b"go notice\n",
         "qorqut_whatsapp/third_party/example.org/mod@v1.0.0/LICENSE": b"module notice\n"}
PYPROJECT = b'[project]\nname = "qorqut-whatsapp"\nversion = "0.1.0"\n'


def umask(value):
    """Set the process mask for one test and put the old one back afterwards."""
    previous = os.umask(value)
    return lambda: os.umask(previous)


class HelperUnpackTests(unittest.TestCase):
    """The export is a small stand-in for the real one: one component that holds the extension folder."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(umask(0o022))
        # A Mac reaches its temporary folder through a link, and the source snapshot refuses a path that crosses one.
        self.root = Path(folder.name).resolve()
        self.export = self.root / "export"
        code = self.export / CODE
        (code / "qorqut_whatsapp/assets").mkdir(parents=True)
        (code / "pyproject.toml").write_bytes(PYPROJECT)
        for name, content in PACKAGE_FILES.items():
            (code / name).write_bytes(content)
        (self.export / FOLDER / "extension.yaml").write_text("contract: 1\nid: whatsapp\n")
        self.seal(self.export)
        self.output = self.root / "prepared"

    @staticmethod
    def seal(export):
        component = {"name": "qorqut-code", "destination": "qorqut-code", "commit": "1" * 40, "tree": "2" * 40}
        component["snapshot_sha256"] = prepare._snapshot.component_digest(export, component, [component])
        (export / "SOURCE-MANIFEST.json").write_bytes(
            prepare._snapshot.canonical({"format": 1, "components": [component]}) + b"\n")

    def wheel(self, built=None, package=None, metadata=None, extra=(), name="qorqut_whatsapp-0.1.0-py3-none-linux_x86_64.whl"):
        """A wheel file like the helper build makes: the package files, the built files and the distribution metadata."""
        path = self.root / name
        files = {**(PACKAGE_FILES if package is None else package), **(BUILT if built is None else built)}
        with zipfile.ZipFile(path, "w") as archive:
            for member, content in files.items():
                info = zipfile.ZipInfo(member)
                info.external_attr = (stat.S_IFREG | (0o755 if member.endswith("whatsapp-personal") else 0o644)) << 16
                archive.writestr(info, content)
            archive.writestr("qorqut_whatsapp-0.1.0.dist-info/METADATA",
                             metadata or "Metadata-Version: 2.1\nName: qorqut-whatsapp\nVersion: 0.1.0\n")
            archive.writestr("qorqut_whatsapp-0.1.0.dist-info/RECORD", "")
            for info, content in extra:
                archive.writestr(info, content)
        return path

    def preparer(self, wheel):
        """A preparer that has copied and validated the export, as ``prepare`` does before it adopts the helper."""
        preparer = prepare.Preparer(self.export, self.output, False, whatsapp=wheel)
        preparer.src = self.output / "src"
        shutil.copytree(self.export, preparer.src, symlinks=True)
        manifest, digest = prepare._snapshot.validate_export(preparer.src)
        preparer.components, preparer.manifest_digest = manifest["components"], digest
        return preparer

    def code(self, preparer):
        return preparer.src / CODE

    def test_the_helper_the_build_record_and_the_notices_land_in_the_source_copy_beside_the_code(self):
        preparer = self.preparer(self.wheel())
        preparer.adopt_whatsapp_helper()
        code = self.code(preparer)
        for name, content in BUILT.items():
            self.assertEqual((code / name).read_bytes(), content, name)
        helper = code / "qorqut_whatsapp/bin/whatsapp-personal"
        self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o755)
        self.assertTrue(os.access(helper, os.X_OK))
        for name in BUILT:
            if name != "qorqut_whatsapp/bin/whatsapp-personal":
                self.assertEqual(stat.S_IMODE((code / name).stat().st_mode), 0o644, name)
        # The extension's own files are the export's, untouched.
        for name, content in PACKAGE_FILES.items():
            self.assertEqual((code / name).read_bytes(), content)

    def test_the_helper_is_executable_whatever_mode_the_wheel_member_records(self):
        path = self.root / "plain.whl"
        with zipfile.ZipFile(path, "w") as archive:
            for member, content in {**PACKAGE_FILES, **BUILT}.items():
                archive.writestr(member, content)  # no permission bits at all
            archive.writestr("qorqut_whatsapp-0.1.0.dist-info/METADATA", "Name: qorqut-whatsapp\nVersion: 0.1.0\n")
        preparer = self.preparer(path)
        preparer.adopt_whatsapp_helper()
        self.assertTrue(os.access(self.code(preparer) / "qorqut_whatsapp/bin/whatsapp-personal", os.X_OK))

    def test_the_source_copy_still_verifies_and_the_receipt_records_the_sealed_manifest(self):
        preparer = self.preparer(self.wheel())
        before = preparer.manifest_digest
        preparer.adopt_whatsapp_helper()
        manifest, digest = prepare._snapshot.validate_export(preparer.src)  # the build, the start and the host check do this
        self.assertNotEqual(digest, before)
        self.assertEqual((preparer.manifest_digest, preparer.components), (digest, manifest["components"]))
        # Only the content digest of the component that holds the folder changed: commit and tree are the export's.
        (component,) = manifest["components"]
        self.assertEqual((component["commit"], component["tree"]), ("1" * 40, "2" * 40))
        preparer.output.mkdir(parents=True, exist_ok=True)
        preparer.write_receipt({"venv": {"python": "3.12", "first_party": [], "packages": {}}})
        receipt = json.loads((preparer.output / "PREPARATION-RECEIPT.json").read_text())
        self.assertEqual(receipt["source_manifest_sha256"], digest)
        self.assertEqual(receipt["source_components"], manifest["components"])

    def test_no_wheel_is_installed_kept_or_recorded_and_the_selection_still_says_whatsapp(self):
        preparer = self.preparer(self.wheel())
        self.assertNotIn("qorqut-whatsapp", {key for key, _ in preparer.wheel_sources()})
        preparer.adopt_whatsapp_helper()
        preparer.output.mkdir(parents=True, exist_ok=True)
        preparer.write_receipt({"venv": {"python": "3.12", "first_party": [], "packages": {}}})
        receipt = json.loads((preparer.output / "PREPARATION-RECEIPT.json").read_text())
        self.assertIs(receipt["selection"]["whatsapp"], True)
        self.assertEqual([row["name"] for row in receipt["wheels"]], [])
        self.assertEqual(sorted(path.name for path in preparer.wheels.glob("*")) if preparer.wheels.exists() else [], [])
        # Without the option the selection says so and the folder gets no helper.
        plain = prepare.Preparer(self.export, self.root / "plain", False)
        self.assertFalse(bool(plain.whatsapp))

    def test_a_wheel_file_that_is_not_the_exports_is_refused_and_nothing_is_written(self):
        for label, package, built, text in (
                ("a changed package file", {**PACKAGE_FILES, "qorqut_whatsapp/extension.py": b"changed\n"}, None, "is not the export's"),
                ("a package file the export lacks", {**PACKAGE_FILES, "qorqut_whatsapp/extra.py": b"x\n"}, None, "is not the export's"),
                ("no helper", None, {k: v for k, v in BUILT.items() if not k.endswith("whatsapp-personal")}, "lacks its built"),
                ("no notices", None, {k: v for k, v in BUILT.items() if "third_party" not in k}, "lacks its built")):
            with self.subTest(label):
                preparer = self.preparer(self.wheel(built=built, package=package, name=f"{label.replace(' ', '_')}.whl"))
                with self.assertRaisesRegex(prepare.PrepareError, text):
                    preparer.adopt_whatsapp_helper()
                self.assertFalse((self.code(preparer) / "qorqut_whatsapp/bin").exists())
                shutil.rmtree(self.output)

    def test_a_wheel_that_is_not_qorqut_whatsapp_at_the_exports_version_is_refused(self):
        for metadata in ("Name: qorqut-other\nVersion: 0.1.0\n", "Name: qorqut-whatsapp\nVersion: 0.2.0\n"):
            with self.subTest(metadata=metadata):
                preparer = self.preparer(self.wheel(metadata=metadata))
                with self.assertRaisesRegex(prepare.PrepareError, "not qorqut-whatsapp at the export's version"):
                    preparer.adopt_whatsapp_helper()
                self.assertFalse((self.code(preparer) / "qorqut_whatsapp/bin").exists())
                shutil.rmtree(self.output)

    def test_names_that_climb_out_or_start_at_the_root_or_are_links_are_refused(self):
        link = zipfile.ZipInfo("qorqut_whatsapp/third_party/link")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        device = zipfile.ZipInfo("qorqut_whatsapp/third_party/device")
        device.external_attr = (stat.S_IFCHR | 0o644) << 16
        for label, extra in (("a climbing name", [("qorqut_whatsapp/third_party/../../../evil", b"x")]),
                             ("a climbing name in the middle", [("qorqut_whatsapp/bin/../../evil", b"x")]),
                             ("an absolute name", [("/etc/evil", b"x")]),
                             ("a name with a backslash", [("qorqut_whatsapp/third_party/a\\b", b"x")]),
                             ("an empty part", [("qorqut_whatsapp/third_party//x", b"x")]),
                             ("a link", [(link, "../../../../etc/passwd")]),
                             ("a special file", [(device, "")])):
            with self.subTest(label):
                preparer = self.preparer(self.wheel(extra=extra, name=f"{label.replace(' ', '_')}.whl"))
                with self.assertRaises(prepare.PrepareError):
                    preparer.adopt_whatsapp_helper()
                self.assertFalse((self.code(preparer) / "qorqut_whatsapp/bin").exists(), label)
                self.assertFalse((self.root / "evil").exists())
                self.assertEqual(prepare._snapshot.validate_export(preparer.src)[1], preparer.manifest_digest)
                shutil.rmtree(self.output)

    def test_a_wheel_that_holds_a_member_twice_is_refused(self):
        with self.assertWarns(UserWarning):
            wheel = self.wheel(extra=[("qorqut_whatsapp/build.json", b"{}")])
        preparer = self.preparer(wheel)
        with self.assertRaisesRegex(prepare.PrepareError, "more than once"):
            preparer.adopt_whatsapp_helper()

    def test_a_file_the_export_already_holds_or_a_link_on_the_way_is_refused(self):
        preparer = self.preparer(self.wheel())
        existing = self.code(preparer) / "qorqut_whatsapp/build.json"
        existing.write_text("old\n")
        with self.assertRaisesRegex(prepare.PrepareError, "already holds"):
            preparer.adopt_whatsapp_helper()
        self.assertEqual(existing.read_text(), "old\n")
        shutil.rmtree(self.output)
        preparer = self.preparer(self.wheel())
        (self.code(preparer) / "qorqut_whatsapp/bin").symlink_to("assets")
        with self.assertRaisesRegex(prepare.PrepareError, "is a link or not a folder"):
            preparer.adopt_whatsapp_helper()
        self.assertEqual(list((self.code(preparer) / "qorqut_whatsapp/assets").iterdir()),
                         [self.code(preparer) / "qorqut_whatsapp/assets/whatsapp.js"])

    def test_a_path_that_is_not_a_wheel_file_is_refused(self):
        for path in (self.root / "missing.whl", self.root / "export"):
            with self.subTest(path=path):
                preparer = self.preparer(path)
                with self.assertRaisesRegex(prepare.PrepareError, "is not a wheel file"):
                    preparer.adopt_whatsapp_helper()
                shutil.rmtree(self.output)
        notes = self.root / "notes.txt"
        notes.write_text("x")
        with self.assertRaisesRegex(prepare.PrepareError, "is not a wheel file"):
            self.preparer(notes).adopt_whatsapp_helper()

    def test_the_export_without_the_extensions_code_part_is_refused(self):
        shutil.rmtree(self.export / CODE / "qorqut_whatsapp")
        self.seal(self.export)
        with self.assertRaisesRegex(prepare.PrepareError, "has no .*qorqut_whatsapp folder"):
            self.preparer(self.wheel()).adopt_whatsapp_helper()


class PrepareOptionTests(unittest.TestCase):
    def test_the_option_stays_and_its_help_says_what_it_does_now(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            prepare.main(["--help"])
        text = " ".join(output.getvalue().split())
        self.assertIn("--with-whatsapp WHEEL", text)
        self.assertIn("no wheel is installed", text)

    def test_the_export_must_hold_the_code_part_project(self):
        self.assertEqual(prepare.REQUIRED_WHATSAPP, [CODE + "/pyproject.toml"])
        self.assertTrue((REPOSITORY / CODE / "pyproject.toml").is_file())
        self.assertFalse((REPOSITORY / FOLDER / "pyproject.toml").exists())

    def test_the_files_taken_from_the_wheel_are_the_files_the_helper_build_must_add(self):
        sys.path.insert(0, str(TOOLS / "distribution"))
        try:
            import runtime_source
        finally:
            sys.path.pop(0)
        wheel_files = {member for member in runtime_source.BUILT_PACKAGE_DATA["qorqut-whatsapp"].values()}
        self.assertEqual(set(prepare.WHATSAPP_BUILT), wheel_files)
        self.assertIn(prepare.WHATSAPP_HELPER, prepare.WHATSAPP_BUILT)


class OlderReceiptTests(unittest.TestCase):
    def test_the_host_check_neither_requires_nor_forbids_a_whatsapp_wheel(self):
        # A receipt made before (with the wheel row, installed in the host environment) and one made now (selection.whatsapp
        # and no wheel row) both read: the check names no WhatsApp wheel among the base or the selected ones.
        check = load("check_installed_host", REPOSITORY / "qorqut-code/app/tools/check_installed_host.py")
        self.assertNotIn("qorqut-whatsapp", check.BASE_WHEELS)
        self.assertNotIn("whatsapp", check.SELECTED_WHEELS)
        self.assertFalse(any("qorqut-whatsapp" in wheels for wheels in check.SELECTED_WHEELS.values()))


class StageTests(unittest.TestCase):
    """``tools/build.py`` stages the folder's ``code/`` part with the licence files its project names."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.build = load("whatsapp_build", REPOSITORY / FOLDER / "tools/build.py")

    def folder(self, licenses=("LICENSE", "LICENSES/GPL-3.0.txt")):
        source = self.root / "folder"
        (source / "code/qorqut_whatsapp").mkdir(parents=True)
        (source / "code/qorqut_whatsapp/__init__.py").write_text("")
        (source / "code/pyproject.toml").write_text(
            '[project]\nname = "qorqut-whatsapp"\nversion = "0.1.0"\nlicense-files = ' + json.dumps(list(licenses)) + "\n")
        (source / "LICENSE").write_text("licence\n")
        (source / "LICENSES").mkdir()
        (source / "LICENSES/GPL-3.0.txt").write_text("gpl\n")
        (source / "native").mkdir()
        (source / "native/main.go").write_text("package main\n")
        (source / "tools").mkdir()
        (source / "tools/build.py").write_text("")
        return source

    def test_the_code_part_and_the_named_licence_files_are_staged_and_the_go_source_and_tools_are_not(self):
        source, stage = self.folder(), self.root / "stage"
        self.build.stage_project(source, stage)
        staged = sorted(path.relative_to(stage).as_posix() for path in stage.rglob("*") if path.is_file())
        self.assertEqual(staged, ["LICENSE", "LICENSES/GPL-3.0.txt", "pyproject.toml", "qorqut_whatsapp/__init__.py"])

    def test_a_licence_file_the_folder_does_not_have_stops_the_build(self):
        source = self.folder(licenses=("LICENSE", "NOTICE-THAT-IS-NOT-THERE"))
        with self.assertRaisesRegex(SystemExit, "NOTICE-THAT-IS-NOT-THERE"):
            self.build.stage_project(source, self.root / "stage")

    def test_the_real_folder_stages_every_licence_file_its_project_names(self):
        import tomllib
        stage = self.root / "real"
        self.build.stage_project(REPOSITORY / FOLDER, stage)
        named = tomllib.loads((stage / "pyproject.toml").read_text())["project"]["license-files"]
        self.assertTrue(named)
        for name in named:
            self.assertTrue((stage / name).is_file(), name)
        self.assertTrue((stage / "qorqut_whatsapp/extension.py").is_file())
        self.assertFalse((stage / "native").exists() or (stage / "tools").exists())


if __name__ == "__main__":
    unittest.main()
