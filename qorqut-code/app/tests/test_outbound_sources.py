"""The outbound file contract, including hosts without a descriptor-relative opener."""

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut.instance_paths import InstancePaths
from qorqut.outbound_files.sources import AuthorizedSource, FileSources, parse_source
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, new_id

from test_extension_names import load_tool


# Run before the first connector import in a fresh interpreter. Keep the real private-file backend for
# bundled instruction reads. Only later imports see the missing flags, as they would on Windows.
NO_ANCHORED_OPEN = """
import json, os, sys, types
sys.path[:0] = json.loads(sys.argv[1])
from qorqut_system import private_files
class LimitedOS(types.ModuleType):
    def __getattr__(self, name):
        if name in {"O_DIRECTORY", "O_NOFOLLOW"}:
            raise AttributeError(name)
        return getattr(os, name)
sys.modules["os"] = LimitedOS("os")
"""


class ConnectorImports(unittest.TestCase):
    def test_shipped_extensions_compose_without_directory_flags(self):
        tool = load_tool()
        tool._COMPOSE = NO_ANCHORED_OPEN + tool._COMPOSE
        self.assertTrue({"whatsapp", "telegram"} <= set(tool.shipped_ids()))

    def test_direct_schema_imports_without_directory_flags(self):
        extensions = load_tool().REPOSITORY / "qorqut-code" / "extensions"
        for connector, module in (("whatsapp", "file_operations"), ("telegram", "media_operations")):
            with self.subTest(connector):
                code = NO_ANCHORED_OPEN + f"""
from qorqut_{connector}.{module} import ARGUMENTS
print(json.dumps(ARGUMENTS))
"""
                paths = [str(extensions / connector / "code"), *sys.path]
                done = subprocess.run([sys.executable, "-I", "-B", "-c", code, json.dumps(paths)],
                                      capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)
                schema = json.loads(done.stdout)
                self.assertTrue({"source", "expected_sha256"} <= set(schema["required"]))
                shapes = schema["properties"]["source"]["oneOf"]
                self.assertEqual([s["properties"]["type"]["const"] for s in shapes], ["workspace", "document"])


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.ctx = InvocationContext(Principal(new_id(), "agent"))
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("CREATE TABLE projects(id, slug); CREATE TABLE documents(project_id, path);")
        self.uow = NS(connection=db)
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        paths = InstancePaths(root, {})
        app = NS(current_context=lambda ctx, uow: ctx)
        self.sources = FileSources(NS(application=app, paths=paths))
        workspace = paths.agent_workspace(self.ctx.agent_id)
        self.request = {"type": "workspace", "path": "exports/report.txt"}
        self.file = workspace / self.request["path"]
        self.file.parent.mkdir(parents=True)
        self.data = b"local fixture"
        self.file.write_bytes(self.data)
        self.binding = dict(self.request, version=1, principal_id=self.ctx.principal_id, scope={"kind": "global"},
                            workspace=f"agents/{self.ctx.agent_id}", workspace_root=str(workspace))

    @contextmanager
    def refused(self, code):
        with self.assertRaises(DomainError) as raised:
            yield
        self.assertEqual(raised.exception.code, code)
        if code == "source_unsupported":
            self.assertIn("file", str(raised.exception).lower())

    def test_missing_or_malformed_bindings_still_fail_validation(self):
        incomplete = dict(self.binding)
        del incomplete["workspace_root"]
        for binding in (None, incomplete, dict(self.binding, version=2), dict(self.binding, workspace_root=None),
                        dict(self.binding, scope={}), dict(self.binding, path="exports/../report.txt")):
            with self.subTest(binding), self.refused("validation_error"):
                self.sources.recheck(self.ctx, binding, self.uow)

    def test_a_registered_document_cannot_be_sent_as_a_workspace_file(self):
        location = self.file.relative_to(self.sources.paths.operations).as_posix()
        self.uow.connection.execute("INSERT INTO documents VALUES(NULL, ?)", (location,))
        with self.refused("forbidden"):
            self.sources.authorize(self.ctx, self.request, self.uow)

    @mock.patch.object(os, "supports_dir_fd", set())
    def test_workspace_authorization_and_rechecks_need_the_opener(self):
        self.assertEqual(parse_source(self.request), self.request)
        with self.refused("validation_error"):
            self.sources.authorize(self.ctx, dict(self.request, path="exports/../report.txt"), self.uow)
        with self.refused("forbidden"):
            self.sources.authorize(InvocationContext(Principal(new_id(), "human")), self.request, self.uow)
        with self.subTest("authorize"), self.refused("source_unsupported"):
            self.sources.authorize(self.ctx, self.request, self.uow)
        with self.refused("source_unsupported"):
            self.sources.recheck(self.ctx, self.binding, self.uow)

    @mock.patch.object(os, "supports_dir_fd", set())
    def test_recheck_compares_every_available_workspace_fact_without_the_opener(self):
        posix = self.binding["workspace_root"].startswith("/")
        different = "/instance/workspace" if posix else str(self.file.parent.parent.with_name("other"))
        foreign = r"C:\instance\workspace" if posix else "/instance/workspace"
        with self.refused("source_changed"):
            self.sources.recheck(self.ctx, dict(self.binding, workspace_root=different), self.uow)
        with self.refused("source_unsupported"):
            self.sources.recheck(self.ctx, dict(self.binding, workspace_root=foreign), self.uow)
        with self.refused("source_changed"):
            self.sources.recheck(self.ctx, dict(self.binding, workspace_root=foreign, workspace="agents/other"), self.uow)
        for root in ("relative", "/instance/../workspace", "C:relative", r"C:\instance\..\workspace", "a\0b"):
            with self.subTest(root), self.refused("validation_error"):
                self.sources.recheck(self.ctx, dict(self.binding, workspace_root=root), self.uow)

    @mock.patch.object(os, "supports_dir_fd", set())
    def test_recheck_preserves_caller_principal_and_registration_refusals_without_the_opener(self):
        with self.refused("forbidden"):
            self.sources.recheck(InvocationContext(Principal(new_id(), "human")), self.binding, self.uow)
        with self.refused("source_changed"):
            self.sources.recheck(self.ctx, dict(self.binding, principal_id=new_id()), self.uow)
        location = self.file.relative_to(self.sources.paths.operations).as_posix()
        self.uow.connection.execute("INSERT INTO documents VALUES(NULL, ?)", (location,))
        with self.refused("forbidden"):
            self.sources.recheck(self.ctx, self.binding, self.uow)

    @mock.patch.object(os, "supports_follow_symlinks", set())
    def test_open_refuses_even_an_already_authorized_source(self):
        for kind in ("workspace", "document"):
            with self.subTest(kind), self.refused("source_unsupported"):
                source = AuthorizedSource(kind, self.binding["workspace_root"], self.request["path"], self.file.name, {})
                with self.sources.open_source(source):
                    self.fail("exposed a stream")

    @mock.patch.object(os, "supports_dir_fd", set())
    def test_document_authority_is_checked_before_refusal_and_can_still_be_rechecked(self):
        request = {"type": "document", "document_id": new_id()}
        row = dict(kind="asset", project_id=None, archived=False, path="files/report.txt", metadata_json={})
        self.sources.runtime.domains = NS(documents=NS(store=NS(get=lambda *args: row)))
        reader = NS(scope_kinds={"global"})
        app = self.sources.app
        app.registry = {"assets_get": reader}
        app.namespace = lambda *args: "global"
        app.authorize = mock.Mock(side_effect=DomainError("forbidden", "Reader denied"))
        with self.refused("forbidden"):
            self.sources.authorize(self.ctx, request, self.uow)
        app.authorize.side_effect = None
        with self.subTest("authorize"), self.refused("source_unsupported"):
            self.sources.authorize(self.ctx, request, self.uow)
        binding = dict(request, version=1, principal_id=self.ctx.principal_id, scope={"kind": "global"},
                       document_kind="asset", reader="assets_get")
        self.assertEqual(self.sources.recheck(self.ctx, binding, self.uow).binding, binding)
        self.assertEqual(app.authorize.call_count, 3)
        row["archived"] = True
        with self.refused("source_archived"):
            self.sources.authorize(self.ctx, request, self.uow)

    @unittest.skipUnless(os.name == "posix", "Requires descriptor-relative Unix file access")
    def test_binding_and_bounded_hashed_copy(self):
        source = self.sources.authorize(self.ctx, self.request, self.uow)
        self.assertEqual(source.binding, self.binding)
        with self.refused("source_changed"):
            self.sources.recheck(self.ctx, dict(self.binding, workspace_root="/other"), self.uow)
        for root in ("relative", r"C:\instance\workspace"):
            with self.subTest(root), self.refused("validation_error"):
                self.sources.recheck(self.ctx, dict(self.binding, workspace_root=root), self.uow)
        sink = io.BytesIO()
        digest = hashlib.sha256(self.data).hexdigest()
        with self.sources.open_source(source) as opened:
            copied = opened.copy_to(sink, limit=len(self.data), chunk_size=2, expected_sha256=digest)
        self.assertTrue(opened.stream.closed)
        self.assertEqual((copied.size, copied.sha256, sink.getvalue()), (len(self.data), digest, self.data))
        self.file.unlink()
        self.assertEqual(self.sources.recheck(self.ctx, self.binding, self.uow).binding, self.binding)
        with self.refused("not_found"), self.sources.open_source(source):
            self.fail("opened a missing file")

    @unittest.skipUnless(os.name == "posix", "Requires descriptor-relative Unix file access")
    def test_changed_size_and_digest_checks_close_the_stream(self):
        source = self.sources.authorize(self.ctx, self.request, self.uow)
        with self.refused("file_too_large"), self.sources.open_source(source) as opened:
            opened.copy_to(io.BytesIO(), limit=1)
        self.assertTrue(opened.stream.closed)
        with self.refused("checksum_mismatch"), self.sources.open_source(source) as opened:
            opened.copy_to(io.BytesIO(), limit=100, expected_sha256="0" * 64)
        self.assertTrue(opened.stream.closed)
        with self.refused("source_changed"), self.sources.open_source(source) as opened:
            self.file.write_bytes(self.data + b"more")
            opened.copy_to(io.BytesIO(), limit=100)
        self.assertTrue(opened.stream.closed)
        self.file.write_bytes(b"")
        with self.refused("file_empty"), self.sources.open_source(source) as opened:
            opened.copy_to(io.BytesIO(), limit=100)
        self.assertTrue(opened.stream.closed)

    @unittest.skipUnless(os.name == "posix", "Requires Unix file links")
    def test_workspace_link_and_type_policy(self):
        source = self.sources.authorize(self.ctx, self.request, self.uow)
        sibling = self.file.with_name("sibling")
        sibling.hardlink_to(self.file)
        with self.refused("source_hardlinked"), self.sources.open_source(source):
            self.fail("opened a hardlinked workspace file")
        with self.sources.open_source(replace(source, kind="document")) as opened:
            self.assertEqual(opened.stream.read(), self.data)
        self.file.unlink()
        self.file.symlink_to(sibling)
        with self.refused("symlink_not_followed"), self.sources.open_source(source):
            self.fail("followed a symlink")
        self.file.unlink()
        self.file.mkdir()
        with self.refused("not_a_regular_file"), self.sources.open_source(source):
            self.fail("opened a directory")
