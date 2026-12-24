"""The release command (``tools/distribution/extension_release.py``): one command that writes the bundles of the given
extension folders and the index that lists them.

The command is loaded as the other tool tests load their tool, the wheels are made with ``make_wheel`` and every bundle
is built by the real ``build_folder``. The tests that download a release over HTTP are ``test_extension_release_download``
and ``test_extension_release_start``, which use ``release`` and ``Server`` from here."""
import http.server
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import zipfile

import yaml

from qorqut import extension_index
from qorqut.bootstrap import extension_bundle as reading

from test_extension_deps import make_wheel
from test_extension_tables_runtime import rename

TESTS = Path(__file__).resolve().parent
FIXTURES = TESTS / "fixtures" / "extension-contract"
EXAMPLE = FIXTURES / "network"
TABLENOTE = FIXTURES / "tablenote"
DISTRIBUTION = TESTS.parents[1] / "tools" / "distribution"
TREG = TESTS.parents[1] / "extensions" / "treg"
BASE = "https://example.invalid/releases/v1.7.0"
INDEX = "extensions-index.json"


def load_tool(name):
    spec = importlib.util.spec_from_file_location(f"tool_{name}", DISTRIBUTION / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = load_tool("extension_release")


def holds(name):
    """The sentence of the wheels folder for a name it may not hold."""
    return f"The wheels folder holds {name}, which is neither a wheel nor a folder named after a bundle platform."


class Server:
    """The files of ``folder`` served over HTTP on this computer: ``127.0.0.1``, on the port the system picks.

    It keeps the request lines it saw, without the protocol (``GET /release/x.tar.gz``), writes nothing to the console,
    and is shut down and closed when the test that made it ends."""

    def __init__(self, folder, case):
        self.lines = []
        lines, folder = self.lines, str(folder)

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *arguments, **keywords):
                super().__init__(*arguments, directory=folder, **keywords)

            def log_message(self, *arguments):
                pass  # Nothing is written to the console.

            def do_GET(self):
                lines.append(f"{self.command} {self.path}")
                super().do_GET()

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        case.addCleanup(self.close)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=60)


class CommandTest(unittest.TestCase):
    """The command over temporary folders: no instance, no server."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.folders = self.root / "extensions"
        self.folders.mkdir()
        self.folder = self.copy(EXAMPLE, "network")
        self.output = self.root / "output"

    def copy(self, source, name, where=None, **changes):
        """A copy of the example ``source`` named ``name`` in these folders (or in ``where``), its manifest changed."""
        target = (where or self.folders) / name
        shutil.copytree(source, target)
        if changes:
            self.manifest(target, **changes)
        return target

    def manifest(self, folder, **changes):
        path = folder / "extension.yaml"
        data = yaml.safe_load(path.read_text())
        data.update(changes)
        path.write_text(yaml.safe_dump(data, sort_keys=False))

    def build(self, folders=None, wheels=None, output=None, base_url=BASE):
        return release.build_release(folders or [self.folder], wheels, "1.7.0", base_url, output or self.output)

    def members(self, path):
        with tarfile.open(path, "r:gz") as tar:
            return [member.name for member in tar.getmembers()]

    def header(self, path):
        with tarfile.open(path, "r:gz") as tar:
            return json.loads(tar.extractfile(reading.HEADER).read())

    def index(self, output=None):
        return json.loads(((output or self.output) / INDEX).read_text())

    def files(self, output=None):
        return sorted(os.listdir(output or self.output))


class FilesTest(CommandTest):
    def test_treg_writes_a_builtin_bundle_and_an_empty_download_index(self):
        summary = self.build([TREG])
        bundle = self.output / "treg-1.0.0-any.tar.gz"
        listing = json.loads((self.output / "builtin-bundles.json").read_text())
        info = {"platform": "any", "file": bundle.name, "sha256": reading.checksum(bundle),
                "size": bundle.stat().st_size}
        self.assertEqual(listing, {"format": 1, "app_version": "1.7.0", "bundles": [
            {"id": "treg", "version": "1.0.0", **info,
             "requires": {"qorqbot": ">=1.7.0", "extensions": []}}]})
        self.assertEqual(self.index()["extensions"], [])
        self.assertEqual(reading.check_bundle(bundle), [])
        self.assertEqual(summary["builtin"], [{"id": "treg", "version": "1.0.0", "bundles": [info]}])

    def test_mixed_release_separates_deliveries_and_is_reproducible(self):
        first, second = self.root / "first", self.root / "second"
        summary = self.build([TREG, self.folder], output=first)
        self.build([TREG, self.folder], output=second)
        self.assertEqual(self.files(first), ["builtin-bundles.json", INDEX, "network-1.0.0-any.tar.gz",
                                             "treg-1.0.0-any.tar.gz"])
        self.assertEqual(self.files(first), self.files(second))
        for name in self.files(first):
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes(), name)
        self.assertEqual([entry["id"] for entry in self.index(first)["extensions"]], ["network"])
        listing = json.loads((first / "builtin-bundles.json").read_text())
        self.assertEqual([entry["id"] for entry in listing["bundles"]], ["treg"])
        self.assertEqual([entry["id"] for entry in summary["builtin"]], ["treg"])

    def test_one_downloadable_folder_writes_its_bundle_and_the_index(self):
        summary = self.build()
        self.assertEqual(self.files(), [INDEX, "network-1.0.0-any.tar.gz"])
        bundle = self.output / "network-1.0.0-any.tar.gz"
        loaded = extension_index.load(self.output / INDEX)
        [entry] = loaded.entries
        [given] = entry.bundles
        self.assertEqual(loaded.app_version, "1.7.0")
        self.assertEqual((entry.id, entry.version), ("network", "1.0.0"))
        self.assertEqual((given.platform, given.url, given.sha256, given.size),
                         ("any", BASE + "/network-1.0.0-any.tar.gz", reading.checksum(bundle), bundle.stat().st_size))
        self.assertEqual(reading.check_bundle(bundle), [])
        self.assertEqual(summary, {"index": str(self.output / INDEX), "app_version": "1.7.0", "base_url": BASE,
                                   "builtin": [],
                                   "extensions": [{"id": "network", "version": "1.0.0", "bundles": [
                                       {"platform": "any", "file": "network-1.0.0-any.tar.gz",
                                        "sha256": reading.checksum(bundle), "size": bundle.stat().st_size}]}]})

    def test_a_base_address_ending_in_a_slash_gives_the_same_index(self):
        self.build()
        other = self.root / "other"
        summary = self.build(output=other, base_url=BASE + "/")
        self.assertEqual((other / INDEX).read_bytes(), (self.output / INDEX).read_bytes())
        self.assertEqual(summary["base_url"], BASE + "/")

    def test_two_downloadable_folders_and_one_built_in(self):
        table = self.copy(TABLENOTE, "tablenote")
        kept = TREG
        summary = self.build([self.folder, table, kept])
        self.assertEqual(self.files(), ["builtin-bundles.json", INDEX, "network-1.0.0-any.tar.gz",
                                        "tablenote-1.0.0-any.tar.gz", "treg-1.0.0-any.tar.gz"])
        self.assertEqual([entry["id"] for entry in self.index()["extensions"]], ["network", "tablenote"])
        self.assertEqual([entry["id"] for entry in summary["extensions"]], ["network", "tablenote"])

    def test_the_same_inputs_write_the_same_bytes(self):
        first, second = self.root / "first", self.root / "second"
        self.build(output=first)
        self.build(output=second)
        self.assertEqual(self.files(first), self.files(second))
        for name in self.files(first):
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes(), name)


class WheelTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.wheels = self.root / "wheels"
        self.wheels.mkdir()

    def needs(self, folder, *requirements):
        """The folder whose code needs ``requirements``, pinned in its ``code/constraints.txt``."""
        pyproject = folder / "code" / "pyproject.toml"
        dependencies = ", ".join(json.dumps(item) for item in requirements)
        pyproject.write_text(pyproject.read_text().replace("[project]\n",
                                                           f"[project]\ndependencies = [{dependencies}]\n", 1))
        self.pins(folder, *requirements)
        return folder

    def pins(self, folder, *requirements):
        (folder / "code" / "constraints.txt").write_text("".join(f"{item}\n" for item in requirements))
        return folder

    def deps(self, path):
        return {name for name in self.header(path)["files"] if f"/{reading.DEPS}/" in name}

    def test_a_wheel_for_every_platform_goes_into_the_bundle_of_the_extension_that_pins_it(self):
        folder = self.needs(self.copy(TABLENOTE, "tablenote"), "qorqbot-tiny-dep==1.0.0")
        wheel = make_wheel(self.wheels)
        unpinned = make_wheel(self.wheels, name="qorqbot-unpinned", version="3.0")
        self.build([folder], self.wheels)
        bundle = self.output / "tablenote-1.0.0-any.tar.gz"
        self.assertEqual(self.header(bundle)["platform"], "any")
        self.assertEqual(self.deps(bundle), {f"tablenote/{reading.DEPS}/{wheel.name}"})
        self.assertFalse([name for name in self.members(bundle) if unpinned.name in name])
        self.assertEqual(reading.check_bundle(bundle), [])
        # The pinned wheel missing from the folder: the builder's own sentence about the requirement, and no output.
        wheel.unlink()
        output = self.root / "missing"
        with self.assertRaisesRegex(ValueError, "which neither Qorqbot nor its wheels give"):
            self.build([folder], self.wheels, output=output)
        self.assertFalse(os.path.lexists(output))

    def test_platform_folders_give_one_bundle_for_each_platform_and_none_for_any(self):
        folder = self.needs(self.copy(TABLENOTE, "tablenote"), "qorqbot-plat==2.0", "qorqbot-pure==1.0")
        pure = make_wheel(self.wheels, name="qorqbot-pure", version="1.0",
                          files={"qorqbot_pure/__init__.py": b"VALUE = 1\n"})
        held = {}
        for platform, tag in (("linux-x86_64", "cp312-cp312-manylinux_2_17_x86_64"),
                              ("mac-arm64", "cp312-cp312-macosx_11_0_arm64")):
            (self.wheels / platform).mkdir()
            held[platform] = make_wheel(self.wheels / platform, name="qorqbot-plat", version="2.0", tag=tag,
                                        files={"qorqbot_plat/__init__.py": b"VALUE = 2\n"})
        only_pure = self.pins(rename(self.root / "variants", "notes", "notes_items"), "qorqbot-pure==1.0")
        summary = self.build([folder, only_pure], self.wheels)
        self.assertEqual(self.files(), [INDEX, "notes-1.0.0-any.tar.gz", "tablenote-1.0.0-linux-x86_64.tar.gz",
                                        "tablenote-1.0.0-mac-arm64.tar.gz"])
        for platform, wheel in held.items():
            bundle = self.output / f"tablenote-1.0.0-{platform}.tar.gz"
            self.assertEqual(self.header(bundle)["platform"], platform)
            self.assertEqual(self.deps(bundle), {f"tablenote/{reading.DEPS}/{pure.name}",
                                                 f"tablenote/{reading.DEPS}/{wheel.name}"})
            self.assertEqual(reading.check_bundle(bundle), [])
        self.assertEqual(self.deps(self.output / "notes-1.0.0-any.tar.gz"),
                         {f"notes/{reading.DEPS}/{pure.name}"})
        value = self.index()
        self.assertEqual([entry["id"] for entry in value["extensions"]], ["notes", "tablenote"])
        self.assertEqual([bundle["platform"] for bundle in value["extensions"][0]["bundles"]], ["any"])
        self.assertEqual([bundle["platform"] for bundle in value["extensions"][1]["bundles"]],
                         ["linux-x86_64", "mac-arm64"])
        self.assertEqual([bundle["platform"] for bundle in summary["extensions"][1]["bundles"]],
                         ["linux-x86_64", "mac-arm64"])
        self.assertEqual([bundle["file"] for bundle in summary["extensions"][1]["bundles"]],
                         ["tablenote-1.0.0-linux-x86_64.tar.gz", "tablenote-1.0.0-mac-arm64.tar.gz"])

    def test_a_wheel_in_a_platform_folder_must_be_built_for_that_platform(self):
        folder = self.needs(self.copy(TABLENOTE, "tablenote"), "qorqbot-plat==2.0")
        (self.wheels / "linux-x86_64").mkdir()
        wheel = make_wheel(self.wheels / "linux-x86_64", name="qorqbot-plat", version="2.0",
                           tag="cp312-cp312-macosx_11_0_arm64")
        output = self.root / "refused"
        with self.assertRaisesRegex(ValueError, re.escape(f"The wheel {wheel.name} is built for another platform "
                                                          "than linux-x86_64.")):
            self.build([folder], self.wheels, output=output)
        self.assertFalse(os.path.lexists(output))


class RefusalTest(CommandTest):
    def refused(self, said, folders=None, wheels=None, output=None):
        """The refusal's sentence, and no folder left behind where the release would have been written."""
        output = output or self.root / "refused"
        with self.assertRaisesRegex(ValueError, re.escape(said)):
            self.build(folders, wheels, output=output)
        self.assertFalse(os.path.lexists(output))

    def test_a_folder_that_breaks_the_manifest_rules_is_refused(self):
        broken = self.copy(EXAMPLE, "network", where=self.root / "broken", version="1.0")
        self.refused("The folder network breaks the contract: ", [broken])

    def test_two_folders_with_one_id_are_refused(self):
        other = self.copy(EXAMPLE, "network", where=self.root / "other")
        self.refused("Two folders have the id network.", [self.folder, other])

    def test_two_ids_the_id_rule_keeps_apart_are_refused(self):
        folders = [self.copy(EXAMPLE, ext_id, id=ext_id) for ext_id in ("ab", "ab_c")]
        self.refused("The folders cannot be indexed together: the extension id ab_c is the id ab followed by _ and "
                     "more.", folders)

    def test_the_wheels_folder_holds_only_wheels_and_platform_folders(self):
        for name, make, said in (
                ("a text file", lambda folder: (folder / "notes.txt").write_text(""), "notes.txt"),
                ("a folder with an underscore", lambda folder: (folder / "linux_x86_64").mkdir(), "linux_x86_64"),
                ("a folder named any", lambda folder: (folder / "any").mkdir(), "any"),
                ("a folder inside a platform folder", lambda folder: (folder / "linux-x86_64" / "inside").mkdir(
                    parents=True), "linux-x86_64/inside")):
            with self.subTest(name):
                wheels = self.root / ("wheels-" + said.replace("/", "-"))
                wheels.mkdir()
                make(wheels)
                self.refused(holds(said), wheels=wheels)

    def test_a_link_in_the_wheels_folder_is_refused(self):
        wheels = self.root / "wheels-link"
        (wheels / "linux-x86_64").mkdir(parents=True)
        (wheels / "linux-x86_64" / "linked.whl").symlink_to(make_wheel(wheels, name="qorqbot-pure", version="1.0"))
        self.refused(holds("linux-x86_64/linked.whl"), wheels=wheels)

    def test_a_wheel_the_reader_refuses_is_refused_with_its_sentence(self):
        wheels = self.root / "wheels-broken"
        wheels.mkdir()
        broken = make_wheel(wheels, name="qorqbot-pure", version="1.0")
        with zipfile.ZipFile(broken, "a") as archive:
            archive.writestr("qorqbot_pure/extra.py", b"")
        self.refused("Wheel RECORD does not cover its exact files", wheels=wheels)

    def test_a_wheels_folder_that_is_not_there_is_refused(self):
        wheels = self.root / "absent-wheels"
        self.refused(f"The wheels folder {wheels} does not exist.", wheels=wheels)

    def test_a_wheels_path_that_is_not_a_folder_is_refused(self):
        wheels = self.root / "wheels.txt"
        wheels.write_text("Not a folder.\n")
        self.refused(f"The wheels folder {wheels} is not a folder.", wheels=wheels)

    def test_an_output_that_exists_is_refused_and_left_as_it_was(self):
        self.output.mkdir()
        kept = self.output / "kept.txt"
        kept.write_text("kept\n")
        with self.assertRaisesRegex(ValueError, re.escape(f"The output folder {self.output} already exists.")):
            self.build()
        self.assertEqual(self.files(), ["kept.txt"])
        self.assertEqual(kept.read_text(), "kept\n")

    def test_an_output_whose_parent_is_missing_is_refused(self):
        output = self.root / "absent" / "output"
        with self.assertRaisesRegex(ValueError, re.escape(f"The folder that is to hold {output} does not exist.")):
            self.build(output=output)
        self.assertFalse((self.root / "absent").exists())


class CommandLineTest(CommandTest):
    def run_tool(self, *arguments):
        return subprocess.run([sys.executable, "-B", str(DISTRIBUTION / "extension_release.py"), *map(str, arguments)],
                              capture_output=True, text=True, timeout=60)

    def arguments(self, output):
        return self.folder, "--app-version", "1.7.0", "--base-url", BASE, "--output", output

    def assertRefusedByTheCommand(self, refused, said):
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(refused.stdout, "")
        self.assertEqual(refused.stderr, f"Extension release: {said}\n")
        self.assertFalse(os.path.lexists(self.output))

    def test_the_command_line_prints_the_summary_and_refuses_with_one_sentence(self):
        printed = self.run_tool(*self.arguments(self.output))
        self.assertEqual(printed.returncode, 0, printed.stderr)
        self.assertEqual(printed.stderr, "")
        summary = json.loads(printed.stdout)
        self.assertEqual((summary["index"], summary["app_version"], summary["base_url"]),
                         (str(self.output / INDEX), "1.7.0", BASE))
        self.assertEqual([bundle["file"] for bundle in summary["extensions"][0]["bundles"]],
                         ["network-1.0.0-any.tar.gz"])
        refused = self.run_tool(*self.arguments(self.output))
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(refused.stdout, "")
        self.assertEqual(refused.stderr,
                         f"Extension release: The output folder {self.output} already exists.\n")

    def test_the_command_line_refuses_a_wheels_folder_that_is_not_there(self):
        wheels = self.root / "absent-wheels"
        self.assertRefusedByTheCommand(self.run_tool(*self.arguments(self.output), "--wheels", wheels),
                                       f"The wheels folder {wheels} does not exist.")

    def test_the_command_line_refuses_a_wheels_path_that_is_not_a_folder(self):
        wheels = self.root / "wheels.txt"
        wheels.write_text("Not a folder.\n")
        self.assertRefusedByTheCommand(self.run_tool(*self.arguments(self.output), "--wheels", wheels),
                                       f"The wheels folder {wheels} is not a folder.")


if __name__ == "__main__":
    unittest.main()
