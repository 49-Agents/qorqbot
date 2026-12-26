"""File access at the boundary between a frozen Telegram document and its snapshot."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from qorqut.instance_paths import InstancePaths
from qorqut_operations.application.plans import utc_clock
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, canonical_hash, new_id, plain
from qorqut_operations.storage.database import ACTIVE_ASSEMBLY
from qorqut_system import anchored_files
from qorqut_telegram import media_payloads
from qorqut_telegram.media_operations import PREPARED, TelegramFiles
from qorqut_telegram.operations import TelegramOperations


@contextmanager
def without(flag):
    """Remove one operation only from the two modules using it, never from the test process."""
    class LocalOS:
        def __getattr__(self, name):
            if name == flag:
                raise AttributeError(name)
            return getattr(os, name)

    system = LocalOS()
    with patch.object(anchored_files, "os", system), patch.object(media_payloads, "os", system):
        yield


class DocumentReuse(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = root / "state"
        self.path = self.state / media_payloads.DIRECTORY / ("a" * 32 + ".media")
        self.data = b"frozen document\n"
        self.ctx = InvocationContext(Principal(new_id(), "agent"))
        self.args = {"source": {"type": "document", "document_id": new_id()}, "purpose": "update",
                     "send_as": "document", "expected_sha256": hashlib.sha256(self.data).hexdigest()}
        self.binding = {"generation": 1, "fingerprint": "local"}
        chat = NS(name="ordubashy", chat_id=123, message_thread_id=None, destination=(123, None))
        doc = dict(kind="asset", project_id=None, archived=False, path="files/report.txt", metadata_json={})
        app = NS(current_context=lambda ctx, uow: ctx, namespace=lambda *args: "global", authorize=Mock(),
                 registry={"assets_get": NS(scope_kinds={"global"})})
        runtime = NS(application=app, paths=InstancePaths(root, {}),
                     domains=NS(documents=NS(store=NS(get=Mock(return_value=doc)))))
        self.addCleanup(ACTIVE_ASSEMBLY.reset, ACTIVE_ASSEMBLY.set(NS(tables={})))
        self.uow = Mock()
        installation = new_id()
        self.uow.repository.return_value.get.return_value = {"installation_id": installation}
        self.lookup = self.uow.connection.execute.return_value.fetchone
        self.lookup.return_value = None
        self.bridge = NS(read=lambda: nullcontext(self.uow), write=Mock(return_value=nullcontext(self.uow)),
                         check_binding=lambda uow: self.binding, wall_state_dir=lambda: self.state,
                         clock=utc_clock, now=lambda: 2, api=Mock())
        self.media = self.bridge.media = media_payloads.MediaPayloads(self.bridge)
        operations = NS(runtime=runtime, app=app, bridge=self.bridge, agent_chat=lambda ctx, uow: (ctx, chat))
        operations.plan = partial(TelegramOperations.plan, operations)
        self.files = TelegramFiles(operations)
        self.files._open = Mock(side_effect=AssertionError("opened the original document"))
        self.media._reap = Mock()
        self.media._require_capacity = Mock(side_effect=AssertionError("started a new reservation"))
        self.media._directory = Mock(wraps=self.media._directory)
        self.media.open_payload = Mock(side_effect=AssertionError("opened the sealed payload"))

        # Freeze real metadata on a simulated capable host. No source file is needed, even on a retry.
        with patch.object(anchored_files, "supported", return_value=True):
            self.plan = self.prepare()
        self.prepared = plain(self.plan.preview)[PREPARED]
        self.row = dict(id="b" * 32, state="ready", installation_id=installation, principal_id=self.ctx.principal_id,
                        request_key=self.prepared["key"], arguments_hash=self.prepared["arguments_hash"],
                        source_binding_json=json.dumps(self.prepared["manifest"]), filename=self.prepared["filename"],
                        expected_sha256=self.args["expected_sha256"], send_as="document", storage_name=self.path.stem,
                        size_bytes=len(self.data), sha256=self.args["expected_sha256"], metadata_json="{}", revision=1,
                        created_at=0, sealed_at=1, expires_at=100, attached_at=None, message_id=None, outbox_id=None,
                        failure_code=None, error_code=None)
        self.lookup.return_value = self.row
        self.original = self.row.copy()

    def prepare(self):
        return self.files.prepare(self.ctx, self.args, NS(idempotency_key="report"), self.uow)

    def tearDown(self):
        self.assertEqual(self.row, self.original)
        self.assertEqual(self.bridge.api.mock_calls, [])
        self.files._open.assert_not_called()
        self.media.open_payload.assert_not_called()
        self.uow.repository.return_value.insert.assert_not_called()

    def refused(self, plan, code, message):
        with self.assertRaisesRegex(DomainError, message) as raised:
            self.files.external(self.ctx, plan)
        self.assertEqual(raised.exception.code, code)
        self.media._directory.assert_not_called()
        self.media._reap.assert_not_called()
        self.bridge.write.assert_not_called()

    def test_missing_directory_flag_still_allows_recheck_and_prepare(self):
        with without("O_DIRECTORY"):
            binding = self.prepared["manifest"]["source"]
            self.assertEqual(self.files.sources.recheck(self.ctx, binding, self.uow).binding, binding)
            replay = self.prepare()
            self.assertEqual(plain(replay.preview)[PREPARED], self.prepared)
            self.refused(replay, "source_unsupported", "snapshot")
        self.assertFalse(self.state.exists())

    def test_missing_snapshot_operations_leave_saved_bytes_untouched(self):
        self.state.mkdir(mode=0o700)
        self.path.parent.mkdir(mode=0o700)
        self.path.write_bytes(self.data)
        before = self.path.stat()
        for operation in ("O_NOFOLLOW", "O_CLOEXEC"):
            with self.subTest(operation), without(operation):
                self.refused(self.prepare(), "source_unsupported", "snapshot")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.path.read_bytes(), self.data)

    def test_snapshot_requires_owner_and_relative_no_follow_stat(self):
        self.media._directory.side_effect = AssertionError("started directory work")
        for operation in ("geteuid", "supports_dir_fd", "supports_follow_symlinks"):
            with self.subTest(operation), without(operation):
                self.refused(self.plan, "source_unsupported", "snapshot")

    def test_new_document_must_still_be_readable_after_prepare(self):
        self.lookup.return_value = None
        with without("O_NOCTTY"):
            self.refused(self.plan, "source_unsupported", "file")
        self.assertFalse(self.state.exists())

    def test_request_validation_precedes_file_access(self):
        with without("O_DIRECTORY"):
            for field, value, message in (("key", "", "request key"), ("filename", "a/b", "filename"),
                                          ("send_as", "other", "send_as")):
                with self.subTest(field):
                    preview, args = plain(self.plan.preview), plain(self.plan.arguments)
                    if field == "send_as":
                        args[field] = value
                        preview[PREPARED]["arguments_hash"] = canonical_hash(args)
                    else:
                        preview[PREPARED][field] = value
                    self.refused(replace(self.plan, preview=preview, arguments=args), "validation_error", message)

    def test_identity_and_reader_authority_precede_file_access(self):
        with without("O_DIRECTORY"):
            self.refused(replace(self.plan, principal_id=new_id()), "invalid_plan", "not prepared")
            with patch.dict(self.binding, generation=2):
                self.refused(self.plan, "binding_changed", "binding changed")
            self.files.app.authorize.side_effect = DomainError("forbidden", "reader denied")
            self.refused(self.plan, "forbidden", "reader denied")

    def test_reservation_uses_current_row_when_source_walk_is_unavailable(self):
        # Simulate a held directory and all the stat operations, but no O_NOCTTY. No Unix file needed.
        system = NS(name="posix", O_RDONLY=0, O_DIRECTORY=1, O_NOFOLLOW=2, O_CLOEXEC=4, O_NONBLOCK=8,
                    open=Mock(), stat=Mock(), fstat=Mock(), close=Mock(), geteuid=Mock(), fdopen=Mock())
        system.supports_dir_fd = {system.open, system.stat}
        system.supports_follow_symlinks = {system.stat}
        self.media._directory.return_value = nullcontext(object())
        with patch.object(anchored_files, "os", system), patch.object(media_payloads, "os", system):
            for current, code in ((dict(self.row, state="staging", lease_expires_at=3), "busy"),
                                  (dict(self.row, state="deleted", failure_code="interrupted"), "staging_failed"),
                                  (dict(self.row, state="deleted"), "payload_unavailable"),
                                  (None, "source_unsupported")):
                with self.subTest(code):
                    self.lookup.side_effect = [self.row, current]
                    with self.assertRaises(DomainError) as raised:
                        self.files.external(self.ctx, self.plan)
                    self.assertEqual(raised.exception.code, code)
                    self.media._require_capacity.assert_not_called()
        self.assertEqual(self.media._directory.call_count, 4)
        self.assertFalse(self.state.exists())

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "geteuid") and os.stat in os.supports_dir_fd
                         and os.stat in os.supports_follow_symlinks
                         and all(getattr(os, flag, None) for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC")),
                         "Checks a real owner-only file relative to a no-follow Unix directory descriptor")
    def test_sealed_document_reuse_does_not_need_source_walk_flags(self):
        self.state.mkdir(mode=0o700)
        self.path.parent.mkdir(mode=0o700)
        self.path.write_bytes(self.data)
        self.path.chmod(0o600)
        before = self.path.stat()
        with patch.object(media_payloads, "_snapshot_problem", wraps=media_payloads._snapshot_problem) as present:
            self.files.external(self.ctx, self.prepare())
            with without("O_NOCTTY"):
                self.assertFalse(anchored_files.supported())
                self.files.external(self.ctx, self.prepare())
            self.assertEqual(present.call_count, 2)
        after = self.path.stat()
        self.assertEqual((after.st_ino, after.st_mode, after.st_mtime_ns), (before.st_ino, before.st_mode, before.st_mtime_ns))
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), self.data)
