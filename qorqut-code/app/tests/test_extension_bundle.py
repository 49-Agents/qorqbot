"""Format 2 extension bundles: the builder (tools/distribution/extension_bundle.py build-folder) and the reading side
(qorqut/bootstrap/extension_bundle.py), plus the format 1 installer's use of the checks it shares with them."""
import base64
import hashlib
import importlib.util
import io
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
from qorqut_system import private_files
import zipfile

import yaml

from qorqut.bootstrap import extension_bundle as reading
from qorqut_system import locks

TESTS = Path(__file__).resolve().parent
EXAMPLE = TESTS / "fixtures" / "extension-contract" / "network"
DISTRIBUTION = TESTS.parents[1] / "tools" / "distribution"


def load_tool(name):
    spec = importlib.util.spec_from_file_location(f"tool_{name}", DISTRIBUTION / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = load_tool("extension_bundle")
installer = load_tool("native_extension")


def make_wheel(directory, name="demo", version="1.0", tag="py3-none-any"):
    """A minimal wheel whose RECORD covers its files."""
    path = Path(directory) / f"{name}-{version}-{tag}.whl"
    info = f"{name}-{version}.dist-info"
    files = {f"{name}/__init__.py": b"", f"{info}/METADATA": f"Name: {name}\nVersion: {version}\n".encode(),
             f"{info}/WHEEL": b"Wheel-Version: 1.0\n"}
    rows = [f"{item},sha256={base64.urlsafe_b64encode(hashlib.sha256(body).digest()).decode().rstrip('=')},{len(body)}"
            for item, body in files.items()] + [f"{info}/RECORD,,"]
    with zipfile.ZipFile(path, "w") as wheel:
        for item, body in files.items():
            wheel.writestr(item, body)
        wheel.writestr(f"{info}/RECORD", "\n".join(rows) + "\n")
    return path


def write_tar(path, members):
    """A hand-made bundle: ``members`` is a list of (TarInfo, bytes or None)."""
    with tarfile.open(path, "w:gz") as archive:
        for info, body in members:
            if body is not None:
                info.size = len(body)
            archive.addfile(info, io.BytesIO(body) if body is not None else None)
    return path


def file_member(name, body):
    return tarfile.TarInfo(name), body


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # Resolved: on macOS the temporary folder is under /var, a symlink to /private/var, and a bundle is checked
        # beside it, on a path without links.
        self.root = Path(temp.name).resolve()
        self.folder = self.root / "source" / "network"
        shutil.copytree(EXAMPLE, self.folder)

    def build(self, name="network.tar.gz", platform="any", wheels=(), folder=None):
        return builder.build_folder(folder or self.folder, platform, self.root / name, wheels)

    def members(self, path):
        with tarfile.open(path, "r:gz") as tar:
            return [member.name for member in tar.getmembers()]

    def header(self, path):
        with tarfile.open(path, "r:gz") as tar:
            return json.loads(tar.extractfile(reading.HEADER).read())

    def hand_made(self, extra=(), drop=(), change=None):
        """A copy of the built network bundle with members added, left out or changed, under the same BUNDLE.json."""
        built = self.build("base.tar.gz")["path"]
        members = []
        with tarfile.open(built, "r:gz") as tar:
            for member in tar.getmembers():
                if member.name in drop:
                    continue
                body = tar.extractfile(member).read()
                if change and member.name == change:
                    body += b"changed"
                members.append((tarfile.TarInfo(member.name), body))
        return write_tar(self.root / "hand.tar.gz", members + list(extra))


class BuildTest(Case):
    def test_the_same_folder_gives_the_same_bytes(self):
        first = self.build("first.tar.gz")
        second = self.build("second.tar.gz")
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual(Path(first["path"]).read_bytes(), Path(second["path"]).read_bytes())

    def test_a_bundle_checks_fine_when_the_temporary_folder_is_reached_through_a_link(self):
        # As on macOS, where the temporary folder is under /var, a symlink to /private/var: the check unpacks beside
        # the bundle and leaves nothing beside it afterwards.
        real = self.root / "real-temporary"
        real.mkdir()
        linked = self.root / "linked-temporary"
        linked.symlink_to(real)
        with mock.patch.object(tempfile, "tempdir", str(linked)):
            built = self.build()["path"]
            self.assertEqual(reading.check_bundle(built), [])
        self.assertEqual({path.name for path in Path(built).parent.iterdir()},
                         {"linked-temporary", "network.tar.gz", "real-temporary", "source"})

    def test_the_bundle_holds_the_folder_and_its_checksums(self):
        result = self.build()
        header = self.header(result["path"])
        self.assertEqual((header["format"], header["id"], header["version"], header["platform"]),
                         (2, "network", "1.0.0", "any"))
        on_disk = {f"network/{path.relative_to(self.folder).as_posix()}"
                   for path in self.folder.rglob("*") if path.is_file()}
        self.assertEqual(set(header["files"]), on_disk)
        self.assertEqual(self.members(result["path"]), [reading.HEADER, *sorted(on_disk)])
        self.assertEqual(header["files"]["network/extension.yaml"],
                         hashlib.sha256((self.folder / "extension.yaml").read_bytes()).hexdigest())
        self.assertEqual(reading.check_bundle(result["path"]), [])

    def test_a_tests_folder_is_left_out(self):
        (self.folder / "tests").mkdir()
        (self.folder / "tests" / "test_network.py").write_text("")
        (self.folder / "plugin" / "skills" / "network" / "tests").mkdir()
        (self.folder / "plugin" / "skills" / "network" / "tests" / "case.md").write_text("")
        result = self.build()
        self.assertFalse([name for name in self.members(result["path"]) if "tests" in name.split("/")])
        self.assertEqual(result["sha256"], self.build("again.tar.gz", folder=self.folder)["sha256"])

    def test_caches_and_compiled_files_are_left_out(self):
        before = self.build("before.tar.gz")["sha256"]
        cache = self.folder / "plugin" / "__pycache__"
        cache.mkdir()
        (cache / "x.cpython-312.pyc").write_bytes(b"\0")
        (self.folder / "plugin" / "stray.pyc").write_bytes(b"\0")
        self.assertEqual(self.build("after.tar.gz")["sha256"], before)

    def test_a_folder_that_breaks_the_contract_is_refused(self):
        (self.folder / "README.md").unlink()
        with self.assertRaisesRegex(ValueError, "README.md is missing"):
            self.build()
        self.assertFalse((self.root / "network.tar.gz").exists())

    def test_the_code_part_is_loaded_before_the_bundle_is_built(self):
        folder = self.root / "source" / "tablenote"
        shutil.copytree(EXAMPLE.parent / "tablenote", folder)
        self.assertEqual(self.build("tablenote.tar.gz", folder=folder)["bundle"]["id"], "tablenote")
        source = folder / "code" / "qorqut_tablenote" / "extension.py"
        source.write_text(source.read_text() + '\nSTATEMENTS = ("CREATE TABLE notes (id TEXT PRIMARY KEY)",)\n')
        with self.assertRaisesRegex(ValueError, "breaks the contract: Its table notes is not named tablenote_… "):
            self.build("refused.tar.gz", folder=folder)
        self.assertFalse((self.root / "refused.tar.gz").exists())
        self.assertEqual([name for name in sys.modules if name.startswith("qorqut_tablenote")], [])

    def test_an_id_that_a_name_qorqbot_can_put_into_a_database_starts_with_is_refused(self):
        from test_extension_tables_runtime import rename
        for ext_id, table in (("agent", "agent_x"), ("table", "table_x")):
            with self.subTest(ext_id):
                folder = rename(self.root / "variants", ext_id, table)
                with self.assertRaisesRegex(ValueError, f"breaks the contract: The new extension id {ext_id} cannot be "
                                                        f"used, as the name {ext_id}_"):
                    self.build(f"{ext_id}.tar.gz", folder=folder)
                self.assertFalse((self.root / f"{ext_id}.tar.gz").exists())

    def test_an_id_that_is_a_shipped_id_followed_by_more_is_refused(self):
        from test_extension_tables_runtime import rename
        folder = rename(self.root / "variants", "fastmail_bot", "fastmail_bot_items")
        with self.assertRaisesRegex(ValueError, "breaks the contract: The extension id fastmail_bot is the id fastmail "
                                                "followed by _ and more."):
            self.build("fastmail_bot.tar.gz", folder=folder)
        self.assertFalse((self.root / "fastmail_bot.tar.gz").exists())

    def test_a_link_in_the_folder_is_refused(self):
        os.symlink(self.folder / "README.md", self.folder / "plugin" / "linked.md")
        with self.assertRaisesRegex(ValueError, "is a symbolic link"):
            self.build()

    def test_a_deps_folder_in_the_source_is_refused(self):
        (self.folder / "deps").mkdir()
        (self.folder / "deps" / "x.txt").write_text("")
        with self.assertRaisesRegex(ValueError, "deps/ folder"):
            self.build()

    def test_wheels_without_code_constraints_are_refused(self):
        with self.assertRaisesRegex(ValueError, "constraints.txt"):
            self.build(wheels=[make_wheel(self.root)])


class WheelTest(Case):
    def setUp(self):
        super().setUp()
        code = self.folder / "code"
        (code / "qorqut_network").mkdir(parents=True)
        (code / "pyproject.toml").write_text('[project]\nname = "qorqut-network"\ndependencies = ["demo==1.0"]\n')
        # The builder loads the code part as a start does, so the factory makes the extension.
        (code / "qorqut_network" / "extension.py").write_text(
            "from qorqut.extensions import Extension\n\n\nclass Network(Extension):\n    id = 'network'\n\n\n"
            "def create(config=None):\n    return Network()\n")
        (code / "constraints.txt").write_text("# Pins of the dependency wheels.\ndemo==1.0\nplat==2.0\n")
        path = self.folder / "extension.yaml"
        data = yaml.safe_load(path.read_text())
        data["code"] = {"factory": "qorqut_network.extension:create"}
        path.write_text(yaml.safe_dump(data, sort_keys=False))
        self.wheels = self.root / "wheels"
        self.wheels.mkdir()

    def test_a_pinned_wheel_goes_to_deps(self):
        wheel = make_wheel(self.wheels)
        result = self.build(wheels=[wheel])
        header = self.header(result["path"])
        self.assertEqual(header["files"]["network/deps/demo-1.0-py3-none-any.whl"],
                         hashlib.sha256(wheel.read_bytes()).hexdigest())
        self.assertIn("network/code/constraints.txt", header["files"])
        self.assertEqual(reading.check_bundle(result["path"]), [])

    def test_an_unpinned_wheel_is_refused(self):
        with self.assertRaisesRegex(ValueError, "not pinned"):
            self.build(wheels=[make_wheel(self.wheels, version="1.1")])

    def test_the_platform_follows_the_wheels(self):
        specific = make_wheel(self.wheels, name="plat", version="2.0", tag="cp312-cp312-manylinux_2_17_x86_64")
        # The code needs demo, so every bundle of it carries the demo wheel.
        demo = make_wheel(self.wheels)
        with self.assertRaisesRegex(ValueError, "built for one platform"):
            self.build(wheels=[specific, demo])
        with self.assertRaisesRegex(ValueError, "any platform"):
            self.build(platform="linux-x86_64", wheels=[make_wheel(self.wheels)])
        result = self.build(platform="linux-x86_64", wheels=[specific, demo])
        self.assertEqual(self.header(result["path"])["platform"], "linux-x86_64")
        self.assertEqual(reading.check_bundle(result["path"]), [])

    def test_a_wheel_built_for_another_platform_is_refused_before_anything_is_written(self):
        demo = make_wheel(self.wheels)
        mac = make_wheel(self.wheels, name="plat", version="2.0", tag="cp312-cp312-macosx_11_0_arm64")
        with self.assertRaises(ValueError) as refused:
            self.build(name="refused.tar.gz", platform="linux-x86_64", wheels=[mac, demo])
        self.assertEqual(str(refused.exception), "The wheel plat-2.0-cp312-cp312-macosx_11_0_arm64.whl is built for "
                                                 "another platform than linux-x86_64.")
        self.assertFalse((self.root / "refused.tar.gz").exists())

    def test_a_wheel_built_for_the_platform_of_the_bundle_is_taken(self):
        mac = make_wheel(self.wheels, name="plat", version="2.0", tag="cp312-cp312-macosx_11_0_arm64")
        result = self.build(platform="mac-arm64", wheels=[mac, make_wheel(self.wheels)])
        self.assertEqual(self.header(result["path"])["platform"], "mac-arm64")
        self.assertEqual(reading.check_bundle(result["path"]), [])

    def test_the_first_wheel_that_is_not_built_for_the_platform_is_the_one_named(self):
        constraints = self.folder / "code" / "constraints.txt"
        constraints.write_text(constraints.read_text() + "second==3.0\n")
        demo = make_wheel(self.wheels)
        linux = make_wheel(self.wheels, name="plat", version="2.0", tag="cp312-cp312-manylinux_2_17_x86_64")
        mac = make_wheel(self.wheels, name="second", version="3.0", tag="cp312-cp312-macosx_11_0_arm64")
        with self.assertRaises(ValueError) as refused:
            self.build(name="refused.tar.gz", platform="linux-x86_64", wheels=[linux, mac, demo])
        self.assertEqual(str(refused.exception), "The wheel second-3.0-cp312-cp312-macosx_11_0_arm64.whl is built for "
                                                 "another platform than linux-x86_64.")
        self.assertFalse((self.root / "refused.tar.gz").exists())

    def test_a_platform_wheel_for_any_bundle_is_refused_by_the_platform_sentence(self):
        specific = make_wheel(self.wheels, name="plat", version="2.0", tag="cp312-cp312-manylinux_2_17_x86_64")
        with self.assertRaises(ValueError) as refused:
            self.build(name="refused.tar.gz", wheels=[specific, make_wheel(self.wheels)])
        self.assertEqual(str(refused.exception),
                         "A wheel is built for one platform, so the bundle needs that platform, not any.")
        self.assertFalse((self.root / "refused.tar.gz").exists())

    def test_a_broken_wheel_is_refused(self):
        wheel = make_wheel(self.wheels)
        with zipfile.ZipFile(wheel, "a") as archive:
            archive.writestr("demo/extra.py", b"")
        with self.assertRaisesRegex(ValueError, "RECORD"):
            self.build(wheels=[wheel])


class CheckTest(Case):
    def test_a_tests_member_is_refused(self):
        found = reading.check_bundle(self.hand_made(extra=[file_member("network/tests/test_x.py", b"")]))
        self.assertEqual(found, ["The bundle holds network/tests/test_x.py, which is inside a tests folder."])

    def test_a_member_not_in_the_header_is_refused(self):
        found = reading.check_bundle(self.hand_made(extra=[file_member("network/plugin/extra.md", b"x")]))
        self.assertEqual(found, ["The bundle holds network/plugin/extra.md, which BUNDLE.json does not list."])

    def test_a_missing_member_is_refused(self):
        found = reading.check_bundle(self.hand_made(drop={"network/README.md"}))
        self.assertEqual(found, ["The bundle lacks network/README.md, which BUNDLE.json lists."])

    def test_a_changed_member_is_refused(self):
        found = reading.check_bundle(self.hand_made(change="network/README.md"))
        self.assertEqual(found, ["The checksum of network/README.md differs from BUNDLE.json."])

    def test_links_parent_paths_and_duplicates_are_refused(self):
        link = tarfile.TarInfo("network/plugin/link.md")
        link.type, link.linkname = tarfile.SYMTYPE, "../../README.md"
        hard = tarfile.TarInfo("network/plugin/hard.md")
        hard.type, hard.linkname = tarfile.LNKTYPE, "network/README.md"
        unsafe = "The bundle holds a link, a special file, a duplicate or an unsafe path."
        for extra in ([(link, None)], [(hard, None)], [file_member("network/../escape.md", b"")],
                      [file_member("/network/absolute.md", b"")], [file_member("network/README.md", b"again")]):
            with self.subTest(extra=extra[0][0].name):
                self.assertEqual(reading.check_bundle(self.hand_made(extra=extra)), [unsafe])
                os.unlink(self.root / "hand.tar.gz")
                os.unlink(self.root / "base.tar.gz")

    def test_the_folder_inside_must_pass_the_checker(self):
        built = self.build("base.tar.gz")["path"]
        members = []
        with tarfile.open(built, "r:gz") as tar:
            header = json.loads(tar.extractfile(reading.HEADER).read())
            for member in tar.getmembers():
                if member.name not in (reading.HEADER, "network/README.md"):
                    members.append((tarfile.TarInfo(member.name), tar.extractfile(member).read()))
        del header["files"]["network/README.md"]
        members.append(file_member(reading.HEADER, json.dumps(header).encode()))
        found = reading.check_bundle(write_tar(self.root / "hand.tar.gz", members))
        self.assertEqual(found, ["README.md is missing at the top of the folder."])

    def test_the_header_version_must_equal_the_manifest(self):
        built = self.build("base.tar.gz")["path"]
        with tarfile.open(built, "r:gz") as tar:
            members = [(tarfile.TarInfo(m.name), tar.extractfile(m).read()) for m in tar.getmembers()]
        header = json.loads(members[0][1])
        header["version"] = "1.0.1"
        members[0] = file_member(reading.HEADER, json.dumps(header).encode())
        found = reading.check_bundle(write_tar(self.root / "hand.tar.gz", members))
        self.assertEqual(found, ["BUNDLE.json has the version 1.0.1 but the manifest has 1.0.0."])

    def test_a_malformed_header_is_refused(self):
        found = reading.check_bundle(write_tar(self.root / "hand.tar.gz", [file_member(reading.HEADER, b"{}")]))
        self.assertEqual(len(found), 1)
        self.assertIn("must have exactly the fields", found[0])
        found = reading.check_bundle(write_tar(self.root / "plain.tar.gz", [file_member("network/README.md", b"")]))
        self.assertEqual(found, ["The bundle has no BUNDLE.json."])

    def test_the_platform_must_follow_the_wheels_also_without_deps(self):
        built = self.build("base.tar.gz")["path"]
        with tarfile.open(built, "r:gz") as tar:
            members = [(tarfile.TarInfo(m.name), tar.extractfile(m).read()) for m in tar.getmembers()]
        header = json.loads(members[0][1])
        header["platform"] = "linux-x86_64"
        members[0] = file_member(reading.HEADER, json.dumps(header).encode())
        found = reading.check_bundle(write_tar(self.root / "hand.tar.gz", members))
        self.assertEqual(found, ["The bundle is for linux-x86_64 but every wheel in it works on any platform."])

    def test_the_header_platform_has_the_bundle_form(self):
        header = self.header(self.build()["path"])
        with self.assertRaisesRegex(ValueError, "must name the platform any, or a platform and processor"):
            reading.bundle_header({**header, "platform": "windows"})
        for good in ("any", "linux-x86_64", "mac-arm64", "mac-x86_64"):
            self.assertTrue(reading.BUNDLE_PLATFORM.fullmatch(good))
        for bad in ("windows", "Linux-x86_64", "linux", "ubuntu24-x86_64", "mac-arm64 "):
            self.assertFalse(reading.BUNDLE_PLATFORM.fullmatch(bad))

    def test_a_file_that_is_also_a_folder_is_refused_before_anything_is_written(self):
        hand = self.hand_made(extra=[file_member("network/README.md/inside.md", b"")])
        self.assertEqual(reading.check_bundle(hand), [
            "The bundle holds network/README.md as a file and also network/README.md/inside.md inside it."])
        target = self.root / "target"
        with self.assertRaisesRegex(ValueError, "as a file and also"):
            reading.unpack(hand, target)
        self.assertFalse(target.exists())

    def test_names_equal_but_for_case_are_refused(self):
        hand = self.hand_made(extra=[file_member("network/readme.md", b"")])
        self.assertEqual(reading.check_bundle(hand), [
            "The bundle holds both network/README.md and network/readme.md, which differ only by case."])

    def test_unpack_takes_only_a_new_or_empty_folder(self):
        built = self.build()["path"]
        target = self.root / "target"
        target.mkdir()
        os.symlink(self.root, target / "network")
        with self.assertRaisesRegex(ValueError, "^A bundle is unpacked only into a new or empty folder.$"):
            reading.unpack(built, target)
        (target / "network").unlink()
        reading.unpack(built, target)
        self.assertTrue((target / "network" / "README.md").is_file())
        with self.assertRaisesRegex(ValueError, "new or empty folder"):
            reading.unpack(built, target)

    def test_an_executable_file_stays_executable(self):
        # Windows keeps no execute bit in a file's mode; its stat gives one to a name the system would run, so the
        # executable file there is a .exe in the same place. Both assertions read the bits the bundle's rule reads.
        source = self.folder / "plugin" / "instructions" / "weekly-review.md"
        name = "weekly-review.exe" if sys.platform == "win32" else source.name
        helper = source.with_name(name)
        if helper != source:
            helper.write_bytes(source.read_bytes())    # a file of its own: the fixture's hooks.yaml still names the .md
        helper.chmod(0o755)
        first = self.build("first.tar.gz")["path"]
        self.assertEqual(Path(first).read_bytes(), Path(self.build("second.tar.gz")["path"]).read_bytes())
        with tarfile.open(first, "r:gz") as tar:
            modes = {member.name: member.mode for member in tar.getmembers()}
        self.assertEqual(modes.pop("network/plugin/instructions/" + name), 0o755)
        self.assertEqual(set(modes.values()), {0o644})
        target = self.root / "target"
        reading.unpack(first, target)
        unpacked = target / "network/plugin/instructions" / name
        self.assertTrue(private_files.mode_of(unpacked.stat(), mask=0o111))
        self.assertFalse(private_files.mode_of((target / "network/README.md").stat(), mask=0o111))

    def test_unpack_writes_only_the_listed_files(self):
        built = self.build()["path"]
        target = self.root / "unpacked"
        header = reading.unpack(built, target)
        written = {path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file()}
        self.assertEqual(written, {reading.HEADER, *header["files"]})
        self.assertEqual((target / "network" / "README.md").read_bytes(), (self.folder / "README.md").read_bytes())


class FormatOneTest(unittest.TestCase):
    """The format 1 installer takes the moved checks from the app module and accepts the optional Telegram package."""
    FACTORY = "qorqut_sample.extension:create"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # Resolved, as in Case: a format 1 bundle is also extracted only on a path without links.
        self.root = Path(temp.name).resolve()
        patch = mock.patch.dict(installer.FACTORIES, {"sample": self.FACTORY})
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_installer_knows_no_bundle_today(self):
        # Every extension that ships is a built-in folder (Telegram was the last optional bundle), so no id has a factory.
        with mock.patch.dict(installer.FACTORIES, clear=True):
            self.assertEqual(installer.FACTORIES, {})
        self.assertEqual(load_tool("native_extension").FACTORIES, {})

    def bundle(self, extra=(), name="sample.tar.gz"):
        wheel = self.root / "qorqut_sample-1.0-py3-none-any.whl"
        if not wheel.exists():
            make_wheel(self.root, name="qorqut_sample", version="1.0")
        value = {"format": 1, "id": "sample", "version": "1.0", "factory": installer.FACTORIES["sample"],
                 "wheels": [{"filename": wheel.name, "sha256": installer.checksum(wheel)}]}
        directory = tarfile.TarInfo("wheels")
        directory.type = tarfile.DIRTYPE
        path = write_tar(self.root / name, [
            file_member("EXTENSION.json", json.dumps(value).encode()), (directory, None),
            file_member("wheels/" + wheel.name, wheel.read_bytes()), *extra])
        return path, installer.checksum(path), wheel

    def test_the_installer_runs_alone_in_the_layout_of_a_download(self):
        """``native_extension.py`` is copied to ``runtime/extension_install.py`` and run with ``python -I``; it finds the
        shared checks in the app source of the download and nowhere else."""
        root = self.root / "qorqbot"
        bootstrap = root / "runtime" / "src" / "qorqut-code" / "app" / "qorqut" / "bootstrap"
        bootstrap.mkdir(parents=True)
        copy = root / "runtime" / "extension_install.py"
        shutil.copy2(DISTRIBUTION / "native_extension.py", copy)
        text = copy.read_text()
        factories = "FACTORIES = {}"
        self.assertIn(factories, text)
        copy.write_text(text.replace(factories, "FACTORIES = " + repr({"sample": self.FACTORY}), 1))
        shutil.copy2(Path(reading.__file__), bootstrap / "extension_bundle.py")

        def run(bundle, sha):
            return subprocess.run([sys.executable, "-I", "-B", root / "runtime" / "extension_install.py", bundle,
                                   "--sha256", sha], cwd=self.root, env={"PATH": os.environ["PATH"]},
                                  capture_output=True, text=True, timeout=30)
        path, sha, _ = self.bundle()
        refused = run(path, "0" * 64)
        self.assertEqual((refused.returncode, refused.stderr.strip()),
                         (1, "Qorqbot extension install: Extension bundle checksum mismatch"))
        # A good bundle passes the shared checks and stops only where this layout has no launcher.
        passed = run(path, sha)
        self.assertEqual(passed.returncode, 1)
        self.assertIn("launch.py", passed.stderr)
        link = tarfile.TarInfo("wheels/link.whl")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        linked, linked_sha, _ = self.bundle(extra=[(link, None)], name="linked.tar.gz")
        self.assertEqual(run(linked, linked_sha).stderr.strip(),
                         "Qorqbot extension install: Duplicate, linked or special archive member")
        (bootstrap / "extension_bundle.py").unlink()
        missing = run(path, sha)
        self.assertIn("The app source with the extension bundle checks is missing", missing.stderr)

    def test_a_format_one_bundle_is_inspected_and_extracted(self):
        path, sha, wheel = self.bundle()
        stage = self.root / "stage"
        value = installer.inspect_bundle(path, sha, stage)
        self.assertEqual(value["id"], "sample")
        self.assertEqual((stage / "wheels" / wheel.name).read_bytes(), wheel.read_bytes())
        self.assertEqual(installer.inspect_wheel(stage / "wheels" / wheel.name)["name"], "qorqut-sample")

    def test_a_format_one_link_is_refused_as_before(self):
        link = tarfile.TarInfo("wheels/link.whl")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        path, sha, _ = self.bundle(extra=[(link, None)])
        with self.assertRaisesRegex(ValueError, "^Duplicate, linked or special archive member$"):
            installer.inspect_bundle(path, sha)
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            installer.inspect_bundle(path, "0" * 64)


if __name__ == "__main__":
    unittest.main()


class LockTest(unittest.TestCase):
    """The installer takes the folder's lock and the instance's lifetime lock; a holder already there stops it with the
    sentence it has always given."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "root"
        for directory in (self.root / "runtime", self.root / "instance" / "operations" / ".runtime", self.root / ".run"):
            directory.mkdir(parents=True)
        mask = os.umask(0o077)
        self.addCleanup(os.umask, mask)

    def hold(self, path):
        handle = path.open("a")
        locks.acquire(handle, exclusive=True, wait=True)
        self.addCleanup(handle.close)

    def install(self):
        with mock.patch.object(installer, "inspect_bundle", return_value={}), \
                mock.patch.object(installer, "load_launcher", return_value=mock.Mock()):
            return installer.install(self.root, self.root / "bundle.tar.gz", "network")

    def test_a_held_folder_lock_stops_the_install_with_the_sentence_it_had(self):
        self.hold(self.root / ".run" / "app.lock")
        with self.assertRaises(ValueError) as caught:
            self.install()
        self.assertEqual(str(caught.exception), "Stop Qorqbot before installing an extension")

    def test_a_held_instance_lock_stops_the_install_with_the_sentence_it_had(self):
        self.hold(self.root / "instance" / "operations" / ".runtime" / "instance-lifetime.lock")
        with self.assertRaises(ValueError) as caught:
            self.install()
        self.assertEqual(str(caught.exception), "Stop the running instance before installing an extension")
