"""A file an extension saves for the owner: into the calling agent's own folder under ``exports/<id>/``, owner-only
modes, never a replacement, plain names only, symbolic links refused, no path or value in an error, and a
file-viewer link that the viewer's own read opens."""
import contextlib
import functools
import json
import logging
import os
from pathlib import Path
import stat
import tempfile
import traceback
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

from qorqut import extension_exports
from qorqut.extension_exports import ExportFolder
from qorqut.extensions import Extension
from qorqut.file_viewer import files
from qorqut.file_viewer.paths import markdown_link, parse_selector, viewer_url
from qorqut.instance_paths import InstancePaths
from qorqut_operations.contracts import DomainError

AGENT = "6f1d0c5e-7a3b-4c52-9d8e-2b1a4f6c9e70"
NAME = "quarterly-figures.csv"
DATA = b"month,total\njan,10\nfeb,12\n"
BAD_NAME = ("validation_error", "The export file name is not usable")
BAD_CONTENT = ("validation_error", "The export file content is not usable")
BAD_AGENT = ("validation_error", "The agent is not usable for an export")
BAD_ID = ("invalid_configuration", "An extension id is a lowercase name")
CONFLICT = ("conflict", "An export file of that name already exists")
UNAVAILABLE = ("file_unavailable", "The export file could not be saved")


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


@contextlib.contextmanager
def umask(value):
    previous = os.umask(value)
    try:
        yield
    finally:
        os.umask(previous)


class Case(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        app = self.root / "source" / "qorqut-code" / "app"
        app.mkdir(parents=True)
        self.instance = self.root / "instance"
        self.operations = self.instance / "operations"
        self.operations.mkdir(parents=True)
        self.paths = InstancePaths(self.instance, {"app": app})
        self.folder = ExportFolder(self.paths, "reports")
        self.workspace = self.operations / "agents" / AGENT
        self.target = self.workspace / "exports" / "reports"

    def tree(self):
        return sorted(str(path) for path in self.root.rglob("*"))

    def made(self):
        """The workspace as an agent that already has one: its folder exists and is not the service's to shape."""
        self.workspace.mkdir(parents=True)

    def assertQuiet(self, problem, *values):
        """The refusal carries no chained cause and names no path, agent or value."""
        self.assertIsNone(problem.__cause__)
        self.assertTrue(problem.__context__ is None or problem.__suppress_context__)
        text = "".join(traceback.format_exception(problem))
        for value in (str(self.root), AGENT, NAME, *values):
            self.assertNotIn(value, text)

    def assertNoTemporary(self):
        left = [path.name for path in self.root.rglob(".incoming-*")]
        self.assertEqual(left, [])

    def refused(self, refusal, call, *arguments):
        with self.assertRaises(DomainError) as caught:
            call(*arguments)
        self.assertEqual((caught.exception.code, caught.exception.message), refusal)
        self.assertQuiet(caught.exception)
        return caught.exception


class SaveTest(Case):
    def test_a_save_writes_the_bytes_and_answers_the_link(self):
        for number, value in enumerate((0o022, 0o077)):
            agent = f"{AGENT[:-1]}{number}"
            workspace = self.operations / "agents" / agent
            workspace.mkdir(parents=True)
            with self.subTest(umask=oct(value)), umask(value):
                answer = self.folder.save(agent, NAME, DATA)
                path = f"agents/{agent}/exports/reports/{NAME}"
                self.assertEqual(answer, {"name": NAME, "size": len(DATA), "path": path, "url": viewer_url(path=path),
                                          "markdown": markdown_link(NAME, viewer_url(path=path))})
                saved = self.operations / path
                self.assertEqual(saved.read_bytes(), DATA)
                self.assertEqual(mode(saved), 0o600)
                for directory in (workspace / "exports", workspace / "exports" / "reports"):
                    self.assertEqual(mode(directory), 0o700)
                self.assertEqual(sorted(os.listdir(workspace / "exports" / "reports")), [NAME])
                self.assertNoTemporary()

    def test_a_missing_workspace_is_made_private_too(self):
        self.folder.save(AGENT, NAME, DATA)
        for directory in (self.operations / "agents", self.workspace, self.workspace / "exports", self.target):
            self.assertEqual(mode(directory), 0o700, directory)
        self.assertEqual(self.target.joinpath(NAME).read_bytes(), DATA)

    def test_the_link_label_is_escaped_for_chat(self):
        answer = self.folder.save(AGENT, "fig_2026.csv", b"x")
        url = "/files/view?path=agents/" + AGENT + "/exports/reports/fig_2026.csv"
        self.assertEqual((answer["url"], answer["markdown"]), (url, "[fig\\_2026.csv](" + url + ")"))

    def test_there_is_no_size_limit_and_any_bytes_are_kept(self):
        big = bytes(range(256)) * 1000
        for name, data in (("empty.txt", b""), ("big.bin", big)):
            answer = self.folder.save(AGENT, name, data)
            self.assertEqual(answer["size"], len(data))
            self.assertEqual((self.target / name).read_bytes(), data)
        self.assertGreater(len(big), 65536)

    def test_the_longest_name_is_kept_and_the_next_is_not(self):
        name = "a" * 120
        self.assertEqual(self.folder.save(AGENT, name, b"x")["name"], name)
        self.refused(BAD_NAME, self.folder.save, AGENT, name + "a", b"x")

    def test_a_second_save_of_a_name_is_a_conflict_and_leaves_the_first(self):
        self.folder.save(AGENT, NAME, DATA)
        self.refused(CONFLICT, self.folder.save, AGENT, NAME, b"other")
        self.assertEqual((self.target / NAME).read_bytes(), DATA)
        self.assertEqual(os.listdir(self.target), [NAME])
        self.assertNoTemporary()

    def test_a_link_already_named_so_is_a_conflict_and_is_not_followed(self):
        outside = self.root / "outside.txt"
        outside.write_bytes(b"keep")
        self.target.mkdir(parents=True)
        os.symlink(outside, self.target / NAME)
        self.refused(CONFLICT, self.folder.save, AGENT, NAME, DATA)
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertNoTemporary()

    def test_the_agent_folder_in_use_is_the_mapped_one(self):
        (self.instance / "config").mkdir()
        (self.instance / "config" / "global-agent-workspaces.json").write_text(
            json.dumps({"version": 1, "agents": {AGENT: "ordubashy"}}))
        answer = self.folder.save(AGENT, NAME, DATA)
        self.assertEqual(answer["path"], f"agents/ordubashy/exports/reports/{NAME}")
        self.assertEqual((self.operations / answer["path"]).read_bytes(), DATA)


class RefusalTest(Case):
    def test_construction_and_the_runtime_create_nothing(self):
        from qorqut.service.runtime import Runtime
        before = self.tree()
        ExportFolder(self.paths, "reports")
        folder = Runtime.extension_exports(SimpleNamespace(paths=self.paths), "reports")
        self.assertEqual((type(folder), folder.extension_id), (ExportFolder, "reports"))
        self.assertEqual(self.tree(), before)

    def test_a_runtime_without_an_instance_folder_refuses(self):
        from qorqut.service.runtime import Runtime
        with self.assertRaises(DomainError) as caught:
            Runtime.extension_exports(SimpleNamespace(paths=None), "reports")
        self.assertEqual(caught.exception.code, "invalid_configuration")

    def test_an_extension_id_is_checked(self):
        before = self.tree()
        for bad in ("Reports", "../x", "", "a-b", "x" * 33, "reports\n", None, 7):
            with self.subTest(bad=bad):
                self.refused(BAD_ID, ExportFolder, self.paths, bad)
        self.assertEqual(self.tree(), before)

    def test_a_name_is_one_plain_file_name(self):
        before = self.tree()
        for bad in ("", ".", "..", "a/b", "a b", ".hidden", "x%y", "x<y", "x>y", "x" * 121, "a\nb", "a\\b",
                    "../x", "\u00e9.csv", None, 7, b"x.csv"):
            with self.subTest(bad=bad):
                self.refused(BAD_NAME, self.folder.save, AGENT, bad, b"x")
        self.assertEqual(self.tree(), before)

    def test_the_content_is_bytes(self):
        before = self.tree()
        for bad in ("text", None, 7, bytearray(b"x"), memoryview(b"x"), ["x"]):
            with self.subTest(bad=type(bad).__name__):
                self.refused(BAD_CONTENT, self.folder.save, AGENT, NAME, bad)
        self.assertEqual(self.tree(), before)

    def test_an_agent_that_is_not_one_plain_segment_is_refused(self):
        before = self.tree()
        for bad in ("", ".", "..", "../x", "a/b", ".hidden", "has space", "x" * 129, None, 7):
            with self.subTest(bad=bad):
                self.refused(BAD_AGENT, self.folder.save, bad, NAME, b"x")
        self.assertEqual(self.tree(), before)

    def test_a_workspace_outside_the_operations_root_is_refused(self):
        elsewhere = self.root / "elsewhere"
        for workspace, message in ((elsewhere, "The agent workspace is outside this instance"),
                                   (self.operations, "Invalid agent workspace"),
                                   (self.operations / "agents" / "..", "Invalid agent workspace")):
            with self.subTest(workspace=workspace.name):
                with mock.patch.object(extension_exports.locations, "agent_workspace", return_value=workspace):
                    self.refused(("forbidden", message), self.folder.save, AGENT, NAME, DATA)
        self.assertFalse(elsewhere.exists())
        self.assertFalse((self.operations / "exports").exists())


class SymlinkTest(Case):
    def setUp(self):
        super().setUp()
        self.outside = self.root / "outside"
        self.outside.mkdir()

    def test_exports_made_a_link_by_the_agent_is_refused(self):
        self.made()
        os.symlink(self.outside, self.workspace / "exports")
        self.refused(UNAVAILABLE, self.folder.save, AGENT, NAME, DATA)
        self.assertEqual(os.listdir(self.outside), [])
        self.assertNoTemporary()

    def test_the_extension_folder_made_a_link_by_the_agent_is_refused(self):
        (self.workspace / "exports").mkdir(parents=True)
        os.symlink(self.outside, self.target)
        self.refused(UNAVAILABLE, self.folder.save, AGENT, NAME, DATA)
        self.assertEqual(os.listdir(self.outside), [])
        self.assertNoTemporary()

    def test_a_folder_that_is_a_file_is_refused(self):
        self.made()
        (self.workspace / "exports").write_bytes(b"x")
        self.refused(UNAVAILABLE, self.folder.save, AGENT, NAME, DATA)
        self.assertEqual((self.workspace / "exports").read_bytes(), b"x")

    def test_the_workspace_made_a_link_is_refused(self):
        (self.operations / "agents").mkdir()
        os.symlink(self.outside, self.workspace)
        self.refused(BAD_AGENT, self.folder.save, AGENT, NAME, DATA)
        self.assertEqual(os.listdir(self.outside), [])

    def test_a_link_on_the_way_is_refused_by_the_walk_itself(self):
        """The workspace the lexical check handed back is still walked without following any link."""
        os.symlink(self.outside, self.operations / "agents")
        with mock.patch.object(extension_exports.locations, "agent_workspace", return_value=self.workspace):
            self.refused(UNAVAILABLE, self.folder.save, AGENT, NAME, DATA)
        self.assertEqual(os.listdir(self.outside), [])

    def test_the_workspace_link_alone_is_refused_by_the_walk_itself(self):
        (self.operations / "agents").mkdir()
        os.symlink(self.outside, self.workspace)
        with mock.patch.object(extension_exports.locations, "agent_workspace", return_value=self.workspace):
            self.refused(UNAVAILABLE, self.folder.save, AGENT, NAME, DATA)
        self.assertEqual(os.listdir(self.outside), [])


class FailureTest(Case):
    def failing(self, name):
        error = OSError(28, "no space left", str(self.target / NAME))
        return mock.patch.object(extension_exports.os, name, side_effect=error)

    def test_an_os_error_is_refused_with_a_fixed_text_and_nothing_left_behind(self):
        for name in ("fsync", "link", "mkdir", "open"):
            with self.subTest(call=name):
                with self.failing(name):
                    with self.assertRaises(DomainError) as caught:
                        self.folder.save(AGENT, NAME, DATA)
                self.assertEqual((caught.exception.code, caught.exception.message),
                                 ("file_unavailable", "The export file could not be saved"))
                self.assertQuiet(caught.exception, "no space left")
                self.assertNoTemporary()
                self.assertFalse((self.target / NAME).exists())

    def test_a_failure_to_make_the_temporary_file_leaves_no_file(self):
        real = os.open

        def failing(path, *arguments, **options):
            if str(path).startswith(".incoming-"):
                raise OSError(28, "no space left", str(path))
            return real(path, *arguments, **options)
        with mock.patch.object(extension_exports.os, "open", side_effect=failing):
            self.refused(UNAVAILABLE, self.folder.save, AGENT, NAME, DATA)
        self.assertEqual(os.listdir(self.target), [])

    def test_a_failure_after_a_conflict_or_a_save_leaves_the_first_file(self):
        self.folder.save(AGENT, NAME, DATA)
        with self.failing("fsync"):
            self.refused(UNAVAILABLE, self.folder.save, AGENT, NAME, b"x")
        self.assertEqual(os.listdir(self.target), [NAME])
        self.assertEqual((self.target / NAME).read_bytes(), DATA)

    def test_nothing_is_logged(self):
        with self.assertNoLogs(level=logging.DEBUG):
            self.folder.save(AGENT, NAME, DATA)
            with self.assertRaises(DomainError):
                self.folder.save(AGENT, NAME, DATA)


class ViewerTest(Case):
    def test_the_viewer_opens_what_was_saved(self):
        answer = self.folder.save(AGENT, NAME, DATA)
        roots = (str(self.operations),)
        selector = parse_selector(parse_qsl(urlsplit(answer["url"]).query), roots)
        self.assertEqual(selector.path, answer["path"])
        opened = files.open_regular(self.operations, selector.path)
        try:
            self.assertEqual((opened.name, opened.size), (NAME, len(DATA)))
            self.assertEqual(opened.read_preview(1 << 20), (DATA, False))
        finally:
            opened.close()


class InstallTest(Case):
    """An extension's ``install(runtime)``, run by the registry's own install path, reaches ``extension_exports`` as it
    reaches ``extension_private``."""

    def test_an_install_gets_the_save_step(self):
        from qorqut import extension_registry
        from qorqut.composition.catalog import builtin_registry
        from qorqut.service.runtime import Runtime

        class Exporting(Extension):
            id = "reports"

            def __init__(self):
                self.exports = None

            def install(self, runtime):
                self.exports = runtime.extension_exports("reports")

        extension = Exporting()
        registry = extension_registry.ExtensionRegistry(
            (), code={"reports": extension_registry.Loaded(extension, (), self.root)})
        operations = builtin_registry()
        runtime = SimpleNamespace(paths=self.paths, registry=operations)
        runtime.extension_exports = functools.partial(Runtime.extension_exports, runtime)
        before = self.tree()
        extension_registry.install_code(runtime, registry, operations)
        self.assertIn("reports", registry.code)
        self.assertEqual((type(extension.exports), extension.exports.extension_id), (ExportFolder, "reports"))
        self.assertEqual(self.tree(), before)
        answer = extension.exports.save(AGENT, NAME, DATA)
        self.assertEqual((self.operations / answer["path"]).read_bytes(), DATA)


if __name__ == "__main__":
    unittest.main()
