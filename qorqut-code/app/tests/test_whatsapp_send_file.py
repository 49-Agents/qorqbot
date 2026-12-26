"""The owner-approved WhatsApp file send on a real store: who may propose, what is copied and frozen, the card's facts, the
caption-only revision, the approval targets, and the program that hands over exactly the approved file once.

The connector is the in-memory stand-in of ``whatsapp_runtime``; no file reaches WhatsApp and nothing contacts it. The files
are made here: a small image, a text file and an OGG/Opus header."""
from contextlib import contextmanager
from dataclasses import replace
import errno
import hashlib
import io
import json
import os
import stat
import sqlite3
import time
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut.agents.resolver import effective_tool_policy
from qorqut.instance_paths import InstancePaths
from qorqut_operations.background.programs import ProgramPending, ProgramResult
from qorqut_operations.contracts import ChangeSet, DomainError, new_id, plain
from qorqut_system import anchored_files

from private_thread_runtime import Policy
from whatsapp_runtime import CHAT, REF, Env, request_id
from qorqut_whatsapp import binding, file_operations, media, media_send
from qorqut_whatsapp.client import UnknownOutcome, media_fingerprint
from qorqut_whatsapp.extension import policy, read_policy
from qorqut_whatsapp.file_operations import OPERATION, WhatsAppFileOperations
from qorqut_whatsapp.operations import OPERATION as TEXT_OPERATION, READ

TEXT = "A note for you"
CAPTION = "Look at this"
FILE_SHA = "0123456789abcdef" * 4


def digest(data):
    return hashlib.sha256(data).hexdigest()


def image_bytes(fmt="PNG", size=(48, 32)):
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", size, (30, 60, 90)).save(buffer, fmt)
    return buffer.getvalue()


def ogg_opus():
    """One Ogg page whose first packet is the Opus identification header."""
    return b"OggS" + bytes(22) + b"\x01" + b"\x13" + b"OpusHead" + b"\x01\x02" + b"0123456789abcdef"


class FileEnv:
    """An ``Env`` with the explicit instance paths the core file sources resolve, the file operation registered, and one
    agent workspace with an ``exports/`` folder to send from."""

    def __init__(self, test, *, linked=True, workers=True, version=2, granted=True):
        self.env = Env(test, linked=linked, workers=workers, version=version, granted=granted)
        env = self.env
        env.rt.paths = InstancePaths(env.root, {})
        env.operations.paths = env.rt.paths
        env.files = WhatsAppFileOperations(env.operations).register(env.rt.application.registry)
        self.workspace = env.rt.paths.agent_workspace(env.coordinator.principal_id)
        self.exports = self.workspace / "exports"
        self.exports.mkdir(parents=True, exist_ok=True)

    def __getattr__(self, name):
        return getattr(self.env, name)

    def put(self, name, data):
        """Save ``data`` under ``exports/<name>`` and answer the workspace source that names it."""
        path = self.exports / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return {"type": "workspace", "path": "exports/" + name}

    def args(self, source, data, *, send_as="document", caption=None, chat_id=CHAT):
        args = {"chat_id": chat_id, "source": source, "expected_sha256": digest(data), "send_as": send_as}
        if caption is not None:
            args["caption"] = caption
        return args

    def propose(self, args, ctx=None):
        result = self.env.invoke(OPERATION, args, ctx)
        assert result.status == "signoff_required", (result.status, plain(result.error) if result.error else None)
        return self.env.signoff(result.signoff["id"])

    def snapshot(self, sha256):
        return binding.outbox_path(self.env.root) / sha256

    def document(self, **overrides):
        """A proposed text file with the facts every test starts from."""
        data = overrides.pop("data", b"a plain report\n")
        source = self.put(overrides.pop("name", "report.txt"), data)
        args = self.args(source, data, caption=CAPTION, **overrides)
        return data, self.propose(args)


def frozen(row):
    """The structured preview fields of one Signoff, by path."""
    changes = row["preview_json"]["changes"]
    assert len(changes) == 1 and changes[0]["resource"]["resource_type"] == "whatsapp_account"
    return {field["path"]: field["after"] for field in changes[0]["fields"]}


def plan_of(row):
    return ChangeSet.from_bytes(row["change_set"], expected_hash=row["payload_hash"])


def job_of(plan):
    changes = [change for change in plan.changes if change.resource.resource_type == "jobs"]
    assert len(changes) == 1
    return plain(changes[0].values)


class AccessTest(unittest.TestCase):
    def test_only_the_bound_global_ordubashy_passes_the_operations_own_check(self):
        env = FileEnv(self)
        refused = (("owner", env.owner), ("general worker", env.worker), ("other ordubashy", env.rt.other),
                   ("project scope", replace(env.coordinator, project_id=new_id())))
        with env.rt.database.read() as uow:
            self.assertEqual(env.operations._access(env.coordinator, uow)["agent_id"], env.coordinator.principal_id)
            for who, context in refused:
                with self.subTest(who), self.assertRaises(DomainError) as raised:
                    env.operations._access(context, uow)
                self.assertEqual(raised.exception.code, "forbidden")

    def test_the_owner_and_other_agents_cannot_propose_and_nothing_is_copied(self):
        env = FileEnv(self)
        data = b"a plain report\n"
        source = env.put("report.txt", data)
        args = env.args(source, data)
        for who, context in (("owner", env.owner), ("general worker", env.worker), ("other ordubashy", env.rt.other)):
            with self.subTest(who):
                self.assertNotEqual(env.invoke(OPERATION, args, context).status, "signoff_required")
        self.assertEqual(env.world["calls"], [])
        self.assertEqual(list(binding.outbox_path(env.root).glob("*")) if binding.outbox_path(env.root).exists() else [], [])

    def test_without_the_program_worker_nothing_can_be_proposed(self):
        env = FileEnv(self, workers=False)
        data = b"a plain report\n"
        self.assertEqual(env.code(OPERATION, env.args(env.put("report.txt", data), data)), "operation_unavailable")

    def test_an_unknown_chat_a_changed_account_or_a_missing_file_are_refused_without_a_snapshot(self):
        env = FileEnv(self)
        data = b"a plain report\n"
        source = env.put("report.txt", data)
        self.assertEqual(env.code(OPERATION, env.args(source, data, chat_id="19990000000@s.whatsapp.net")), "not_found")
        env.world["ref"] = "cd" * 32
        self.assertEqual(env.code(OPERATION, env.args(source, data)), "forbidden")
        env.world["ref"] = REF
        self.assertEqual(env.code(OPERATION, env.args({"type": "workspace", "path": "exports/missing.txt"}, data)),
                         "not_found")
        self.assertEqual(env.world["media"], [])
        self.assertFalse(binding.outbox_path(env.root).exists() and any(binding.outbox_path(env.root).iterdir()))


class FreezeTest(unittest.TestCase):
    def setUp(self):
        self.env = FileEnv(self)
        self.data = b"a plain report\n"
        self.source = self.env.put("report.txt", self.data)
        self.outbox = binding.outbox_path(self.env.root)
        self.descriptors = []
        create = self.env.files.outbox.temporary

        def record(folder):
            name, fd = create(folder)
            self.descriptors.append((fd, os.fstat(fd)))
            return name, fd

        self.env.files.outbox.temporary = record

    def freeze(self, expected=None):
        with self.env.rt.database.read() as uow:
            return self.env.files._freeze(self.env.coordinator, {"source": self.source}, "document",
                                          digest(self.data) if expected is None else expected, "", uow)

    def fail_fdopen(self, module, error):
        # Fail just the requested stream setup, leaving the other end of the copy and the runtime alone.
        class LocalOS:
            def __getattr__(self, name):
                return getattr(os, name)

        local = LocalOS()
        local.fdopen = mock.Mock(side_effect=error)
        self.enterContext(mock.patch.object(module, "os", local))
        return local.fdopen

    def assert_outbox(self, created, *names):
        # An unlinked file can still be open. Only close a leak if the descriptor still identifies that file.
        live = []
        for fd, original in self.descriptors:
            try:
                current = os.fstat(fd)
            except OSError as exc:
                self.assertEqual(exc.errno, errno.EBADF)
            else:
                if os.path.samestat(original, current):
                    live.append(fd)
                    os.close(fd)
        entries = [path.name for path in self.outbox.iterdir()] if self.outbox.exists() else []
        self.assertEqual(entries, list(names))
        self.assertEqual(live, [], "Temporary snapshot still open")
        self.assertEqual(len(self.descriptors), created)
        self.assertEqual(self.outbox.exists(), bool(created))
        self.assertEqual(self.env.world["media"], [])

    @unittest.skipUnless(anchored_files.supported(), "Requires a descriptor walk to reach the missing file")
    def test_missing_source_never_starts_the_outbox(self):
        (self.env.exports / "report.txt").unlink()
        with self.assertRaises(DomainError) as raised:
            self.freeze()
        self.assertEqual(raised.exception.code, "not_found")
        self.assert_outbox(0)

    @unittest.skipUnless(anchored_files.supported(), "Requires a descriptor walk to reach source stream setup")
    def test_late_unsupported_open_never_starts_the_outbox(self):
        opening = self.fail_fdopen(anchored_files, OSError(errno.ENOTSUP, "unsupported"))
        with self.assertRaises(DomainError) as raised:
            self.freeze()
        opening.assert_called_once()
        self.assertEqual(raised.exception.code, "source_unsupported")
        self.assert_outbox(0)

    @unittest.skipUnless(anchored_files.supported(), "Requires an open workspace source to reach output stream setup")
    def test_output_stream_setup_failure_closes_and_discards_the_temporary(self):
        self.fail_fdopen(file_operations, OSError("cannot wrap output"))
        with self.assertRaisesRegex(OSError, "cannot wrap output"):
            self.freeze()
        self.assert_outbox(1)

    @unittest.skipUnless(anchored_files.supported(), "Requires an open workspace source to exercise source close")
    def test_source_close_failure_cannot_seal_the_copy(self):
        open_source = self.env.files.sources.open_source

        @contextmanager
        def fail_close(authorized):
            with open_source(authorized) as opened:
                yield opened
            raise OSError("source close failed")

        with mock.patch.object(self.env.files.sources, "open_source", fail_close), \
                self.assertRaisesRegex(OSError, "source close failed"):
            self.freeze()
        self.assert_outbox(1)

    @unittest.skipUnless(anchored_files.supported(), "Requires an open workspace source for the hashed copy")
    def test_checksum_mismatch_closes_and_discards_the_temporary(self):
        with self.assertRaises(DomainError) as raised:
            self.freeze("0" * 64)
        self.assertEqual(raised.exception.code, "checksum_mismatch")
        self.assert_outbox(1)

    @unittest.skipUnless(anchored_files.supported(), "Requires a descriptor walk to seal a real workspace file")
    def test_success_closes_the_descriptor_and_keeps_only_the_sealed_file(self):
        result = self.freeze()
        sha256 = digest(self.data)
        self.assertEqual(result["sha256"], sha256)
        self.assert_outbox(1, sha256)
        self.assertEqual(self.env.snapshot(sha256).read_bytes(), self.data)


class PrepareTest(unittest.TestCase):
    def test_the_preview_shows_the_exact_file_the_chat_and_the_caption(self):
        env = FileEnv(self)
        data, row = env.document()
        shown = frozen(row)
        self.assertEqual(shown["chat_id"], CHAT)
        self.assertEqual(shown["chat_name"], "Dana")
        self.assertEqual(shown["file_name"], "report.txt")
        self.assertEqual(shown["file_kind"], "document")
        self.assertEqual(shown["file_mime"], "text/plain")
        self.assertEqual(shown["file_size"], len(data))
        self.assertEqual(shown["file_sha256"], digest(data))
        self.assertEqual(shown["caption"], CAPTION)
        self.assertEqual(shown["thumbnail"], "")
        self.assertEqual(row["preview_json"]["effects"],
                         [f"After approval, sends exactly this file (SHA-256 {digest(data)[:12]}) to exactly this chat from "
                          "the owner's personal WhatsApp. Delivery and reading are not confirmed."])
        self.assertEqual(row["category"], "internal_change")
        self.assertEqual(row["operation_name"], OPERATION)

    def test_the_job_names_the_file_operation_and_exactly_the_frozen_file(self):
        env = FileEnv(self)
        data, row = env.document()
        job = env.approve(row)
        self.assertEqual(job["kind"], "whatsapp.send")
        self.assertEqual(job["definition_ref_json"]["whatsapp_send_file"], {"operation": OPERATION,
                                                                            "agent_id": env.coordinator.principal_id})
        arguments = job["arguments_json"]
        self.assertEqual(arguments["account_ref"], REF)
        self.assertEqual(arguments["chat_id"], CHAT)
        self.assertEqual(arguments["caption"], CAPTION)
        self.assertEqual(arguments["file"], {"sha256": digest(data), "name": "report.txt", "kind": "document",
                                             "mime": "text/plain", "size": len(data)})
        self.assertEqual(env.world["media"], [])

    def test_an_image_is_checked_and_kept_as_a_small_thumbnail(self):
        env = FileEnv(self)
        data, row = env.document(name="picture.png", data=image_bytes("PNG"), send_as="image")
        shown = frozen(row)
        self.assertEqual((shown["file_kind"], shown["file_mime"]), ("image", "image/png"))
        self.assertTrue(shown["thumbnail"].startswith("data:image/jpeg;base64,"), shown["thumbnail"][:40])
        self.assertLess(len(shown["thumbnail"]), 64 * 1024)
        snapshot = env.snapshot(digest(data))
        self.assertTrue(snapshot.is_file())
        self.assertEqual(stat.S_IMODE(snapshot.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(binding.outbox_path(env.root).stat().st_mode), 0o700)
        self.assertEqual(snapshot.read_bytes(), data)

    def test_a_webp_image_is_accepted_and_another_file_type_is_not(self):
        env = FileEnv(self)
        data, row = env.document(name="picture.webp", data=image_bytes("WEBP"), send_as="image")
        self.assertEqual(frozen(row)["file_mime"], "image/webp")
        text = b"not an image at all"
        self.assertEqual(env.code(OPERATION, env.args(env.put("fake.png", text), text, send_as="image")), "media_invalid")

    def test_a_hash_mismatch_a_file_over_the_limit_and_a_plain_file_as_voice_are_refused(self):
        env = FileEnv(self)
        data = b"a plain report\n"
        source = env.put("report.txt", data)
        wrong = {**env.args(source, data), "expected_sha256": "0" * 64}
        self.assertEqual(env.code(OPERATION, wrong), "checksum_mismatch")
        large = b"\0" * (media_send.LIMITS["image"] + 1)
        self.assertEqual(env.code(OPERATION, env.args(env.put("large.bin", large), large, send_as="image")),
                         "file_too_large")
        not_opus = b"OggS" + bytes(22) + b"\x01" + b"\x07" + b"NotOpus"
        result = env.invoke(OPERATION, env.args(env.put("note.ogg", not_opus), not_opus, send_as="voice"))
        error = plain(result.error)
        self.assertEqual(error["code"], "media_invalid")
        self.assertEqual(error["message"], "A voice note must be an OGG/Opus file; send it as audio instead")
        self.assertEqual(env.world["media"], [])

    def test_an_ogg_opus_voice_note_is_sent_as_audio_ogg_opus(self):
        env = FileEnv(self)
        data = ogg_opus()
        row = env.propose(env.args(env.put("note.ogg", data), data, send_as="voice"))
        self.assertEqual(frozen(row)["file_mime"], "audio/ogg; codecs=opus")

    def test_an_audio_file_or_a_voice_note_cannot_carry_a_caption(self):
        env = FileEnv(self)
        for kind, name, data in (("audio", "song.mp3", b"not really audio"), ("voice", "note.ogg", ogg_opus())):
            with self.subTest(kind):
                error = plain(env.invoke(OPERATION, env.args(env.put(name, data), data, send_as=kind, caption=CAPTION)).error)
                self.assertEqual((error["code"], error["message"]),
                                 ("validation_error", "WhatsApp audio cannot carry a caption"))
        data = ogg_opus()
        self.assertEqual(env.propose(env.args(env.put("note.ogg", data), data, send_as="voice"))["state"], "pending")

    def test_the_same_file_proposed_twice_keeps_one_snapshot(self):
        env = FileEnv(self)
        data = b"a plain report\n"
        source = env.put("report.txt", data)
        env.propose(env.args(source, data))
        snapshot = env.snapshot(digest(data))
        first = snapshot.stat().st_ino
        env.propose(env.args(source, data))
        self.assertEqual(snapshot.stat().st_ino, first)
        self.assertEqual([path.name for path in binding.outbox_path(env.root).iterdir()], [digest(data)])

    def test_proposing_a_file_again_dates_its_snapshot_from_that_proposal(self):
        env = FileEnv(self)
        data = b"a plain report\n"
        source = env.put("report.txt", data)
        env.propose(env.args(source, data))
        snapshot = env.snapshot(digest(data))
        old = time.time() - 13 * 24 * 60 * 60
        os.utime(snapshot, (old, old))
        env.propose(env.args(source, data))
        self.assertGreater(snapshot.stat().st_mtime, time.time() - 60)
        self.assertEqual(snapshot.read_bytes(), data)

    def test_a_file_that_is_not_in_the_owners_workspace_is_refused(self):
        env = FileEnv(self)
        data = b"a plain report\n"
        outside = env.workspace / "notes" / "secret.txt"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_bytes(data)
        self.assertEqual(env.code(OPERATION, env.args({"type": "workspace", "path": "notes/secret.txt"}, data)),
                         "validation_error")


class ReviseTest(unittest.TestCase):
    def test_revise_changes_only_the_caption_and_keeps_the_frozen_file(self):
        env = FileEnv(self)
        data, row = env.document()
        with env.rt.database.read() as uow:
            revised = env.files.revise(env.coordinator, plan_of(row), {"caption": "A better caption"}, uow)
        before, after = frozen(row), plain(revised.preview)
        fields = {field["path"]: field["after"] for field in after["changes"][0]["fields"]}
        for key in ("chat_id", "chat_name", "file_name", "file_kind", "file_mime", "file_size", "file_sha256", "thumbnail"):
            self.assertEqual(fields[key], before[key], key)
        self.assertEqual(fields["caption"], "A better caption")
        self.assertEqual(revised.arguments["caption"], "A better caption")
        self.assertEqual(revised.arguments["expected_sha256"], digest(data))
        self.assertEqual(job_of(revised)["arguments_json"]["file"], job_of(plan_of(row))["arguments_json"]["file"])
        self.assertEqual(job_of(revised)["arguments_json"]["caption"], "A better caption")

    def test_revise_refuses_a_caption_on_audio_and_a_missing_snapshot(self):
        env = FileEnv(self)
        data = ogg_opus()
        source = env.put("note.ogg", data)
        row = env.propose(env.args(source, data, send_as="voice"))
        with env.rt.database.read() as uow:
            with self.assertRaises(DomainError) as raised:
                env.files.revise(env.coordinator, plan_of(row), {"caption": CAPTION}, uow)
        self.assertEqual(raised.exception.code, "validation_error")
        env.snapshot(digest(data)).unlink()
        with env.rt.database.read() as uow:
            with self.assertRaises(DomainError) as raised:
                env.files.revise(env.coordinator, plan_of(row), {"caption": ""}, uow)
        self.assertEqual((raised.exception.code, raised.exception.message),
                         ("file_unavailable", "file no longer available; propose again"))


class TargetsTest(unittest.TestCase):
    def test_the_targets_bind_the_account_chat_file_and_caption(self):
        env = FileEnv(self)
        data, row = env.document()
        plan = plan_of(row)
        with env.rt.database.read() as uow:
            env.files.validate_targets(env.coordinator, plan, uow)
            for changed in (replace(plan, arguments={**plain(plan.arguments), "caption": "Another"}),
                            replace(plan, arguments={**plain(plan.arguments), "chat_id": "15551239999@s.whatsapp.net"}),
                            replace(plan, arguments={**plain(plan.arguments), "expected_sha256": "0" * 64})):
                with self.assertRaises(DomainError) as raised:
                    env.files.validate_targets(env.coordinator, changed, uow)
                self.assertEqual(raised.exception.code, "forbidden")
                self.assertIn("propose again", raised.exception.message)
        job = job_of(plan)["arguments_json"]
        deviated = {**job, "file": {**job["file"], "sha256": "0" * 64}}
        changes = tuple(replace(change, values={**plain(change.values), "arguments_json": deviated})
                        if change.resource.resource_type == "jobs" else change for change in plan.changes)
        with env.rt.database.read() as uow:
            with self.assertRaises(DomainError) as raised:
                env.files.validate_targets(env.coordinator, replace(plan, changes=changes), uow)
        self.assertEqual(raised.exception.code, "forbidden")

    def test_the_installation_changing_after_the_proposal_blocks_the_approval(self):
        env = FileEnv(self)
        data, row = env.document()
        value = json.loads(binding.root_binding(env.root).read_text())
        value["managed_send"]["account_ref"] = "cd" * 32
        binding.root_binding(env.root).write_text(json.dumps(value))
        result = env.rt.signoffs.review(env.owner, row["id"], decision="approve", **env.binding_of(row))
        env.rt.signoffs.run_one(row["id"])
        self.assertNotEqual(env.signoff(row["id"])["state"], "applied", result.status)
        self.assertEqual(env.jobs(), [])


class ProgramTest(unittest.TestCase):
    def test_the_program_sends_the_approved_file_once_and_keeps_the_snapshot(self):
        env = FileEnv(self)
        data, row = env.document()
        job = env.approve(row)
        result = env.run(job)
        self.assertIsInstance(result, ProgramResult)
        self.assertEqual(env.world["media"], [(CHAT, "document", digest(data), "report.txt", "text/plain", CAPTION)])
        self.assertEqual(result.data["receipt"]["state"], "accepted")
        self.assertEqual(result.data["operation"], OPERATION)
        # Another proposal of the same file may still be pending: the sealed copy stays.
        self.assertTrue(env.snapshot(digest(data)).exists())
        self.assertEqual(env.snapshot(digest(data)).read_bytes(), data)
        again = env.run(job, attempts=2)
        self.assertIsInstance(again, ProgramResult)
        self.assertEqual(len(env.world["media"]), 1)
        database = binding.private_path(env.root) / "sent-files.sqlite3"
        with sqlite3.connect(database) as db:
            rows = db.execute("SELECT chat_id,sha256,source FROM sent_files").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][:2], (CHAT, digest(data)))
        self.assertEqual(json.loads(rows[0][2]), {"type": "workspace", "path": "exports/report.txt"})

    def test_record_failure_does_not_fail_an_accepted_send_or_its_recovery(self):
        from qorqut_whatsapp import sent
        env = FileEnv(self)
        _, row = env.document()
        job = env.approve(row)
        with mock.patch.object(sent, "record", side_effect=OSError("private path and message")):
            with self.assertLogs("qorqut_whatsapp.program", level="WARNING") as logs:
                result = env.run(job)
                recovered = env.run(job, attempts=2)
        self.assertEqual(result.data["receipt"]["state"], "accepted")
        self.assertEqual(recovered.data["receipt"]["state"], "accepted")
        self.assertEqual(len(env.world["media"]), 1)
        self.assertEqual(len(logs.output), 2)
        self.assertTrue(all("private path and message" not in line for line in logs.output))

    def test_sent_lookup_shows_recorded_source_missing_record_and_same_hash_copies(self):
        from qorqut_whatsapp import sent
        env = FileEnv(self)
        data, row = env.document()
        first = env.approve(row)
        receipt = env.run(first).data["receipt"]
        other = "15551230002@s.whatsapp.net"
        env.world["chats"][other] = "Nils"
        second = env.approve(env.propose(env.args({"type": "workspace", "path": "exports/report.txt"}, data, chat_id=other)))
        second_receipt = env.run(second).data["receipt"]
        env.operations.reader_factory = lambda socket: NS(read=lambda args: {"messages": [
            {"chat_id": other, "id": second_receipt["message_id"], "kind": "document", "can_open": True}
        ] if args.get("message_id") == second_receipt["message_id"] else []})
        page = {"messages": [
            {"chat_id": CHAT, "id": receipt["message_id"], "kind": "document", "text": ""},
            {"chat_id": CHAT, "id": "untracked", "kind": "image", "text": "", "sha256": digest(data)},
        ]}
        with env.rt.database.read() as uow:
            result = sent.enrich(env.operations, env.coordinator, uow, page, [], "unused")
        tracked, untracked = result["messages"]
        self.assertEqual(tracked["source"], {"type": "workspace", "path": "exports/report.txt"})
        self.assertTrue(tracked["source_exists"])
        self.assertTrue(tracked["outbox_copy"])
        self.assertEqual(tracked["sha256"], digest(data))
        self.assertEqual(tracked["copies"], [{"chat_id": other, "message_id": second_receipt["message_id"]}])
        self.assertIsNone(untracked["source"])
        self.assertIn("sent before source tracking", untracked["source_note"])
        (env.exports / "report.txt").write_bytes(b"x" * len(data))
        with env.rt.database.read() as uow:
            result = sent.enrich(env.operations, env.coordinator, uow, {"messages": [tracked]}, [], "unused")
        self.assertFalse(result["messages"][0]["source_exists"])

    def test_two_proposals_of_one_file_to_two_chats_each_stay_sendable(self):
        env = FileEnv(self)
        data = b"a plain report\n"
        source = env.put("report.txt", data)
        other = "15551230002@s.whatsapp.net"
        env.world["chats"][other] = "Nils"
        first = env.approve(env.propose(env.args(source, data)))
        second = env.approve(env.propose(env.args(source, data, caption="For Nils", chat_id=other)))
        self.assertEqual(first["arguments_json"]["file"], second["arguments_json"]["file"])
        self.assertEqual(env.run(first).data["receipt"]["state"], "accepted")
        self.assertTrue(env.snapshot(digest(data)).exists())
        self.assertEqual(env.run(second).data["receipt"]["state"], "accepted")
        self.assertEqual([(chat, sha256) for chat, _, sha256, *_ in env.world["media"]],
                         [(CHAT, digest(data)), (other, digest(data))])

    def test_a_changed_or_missing_snapshot_is_refused_without_sending(self):
        for damage in ("changed", "missing"):
            with self.subTest(damage):
                env = FileEnv(self)
                data, row = env.document()
                job = env.approve(row)
                snapshot = env.snapshot(digest(data))
                if damage == "changed":
                    snapshot.write_bytes(b"x" * len(data))
                else:
                    snapshot.unlink()
                with self.assertRaises(DomainError) as raised:
                    env.run(job)
                self.assertEqual((raised.exception.code, raised.exception.message),
                                 ("file_unavailable", "file no longer available; propose again"))
                self.assertEqual(env.world["media"], [])
                self.assertEqual([name for name, _ in env.world["calls"] if name == "send_media"], [])

    def test_an_unknown_outcome_stays_unknown_and_keeps_the_snapshot(self):
        env = FileEnv(self)
        data, row = env.document()
        job = env.approve(row)
        env.world["failures"]["send_media"] = UnknownOutcome()
        self.assertIsInstance(env.run(job), ProgramPending)
        self.assertEqual(env.world["media"], [])
        self.assertTrue(env.snapshot(digest(data)).exists())
        # The dispatch intent is durable now: every later attempt is receipt-only, and the copy is never resubmitted.
        with self.assertRaises(DomainError) as raised:
            env.run(job, attempts=8)
        self.assertEqual(raised.exception.code, "external_unconfirmed")
        self.assertEqual(env.world["media"], [])
        self.assertTrue(env.snapshot(digest(data)).exists())

    def test_a_job_not_backed_by_the_file_operation_is_refused(self):
        env = FileEnv(self)
        data, row = env.document()
        job = env.approve(row)
        args = job["arguments_json"]
        control = env.control(job)
        control.job["definition_ref_json"] = {}
        with self.assertRaises(DomainError) as raised:
            env.program.run(control, args)
        self.assertEqual(raised.exception.code, "forbidden")
        with self.assertRaises(DomainError):
            env.program.run(env.control(job), {**args, "caption": "Something else entirely"})
        with self.assertRaises(DomainError):
            env.program.run(env.control(job), {**args, "file": {**args["file"], "sha256": "0" * 64}})
        self.assertEqual(env.world["media"], [])

    def test_the_registered_program_accepts_a_file_job_and_refuses_a_mixed_shape(self):
        env = FileEnv(self)
        program = env.rt.programs.get("whatsapp.send")
        file = {"sha256": FILE_SHA, "name": "report.txt", "kind": "document", "mime": "text/plain", "size": 12}
        program["validate"]({"scope": "global", "account_ref": REF, "chat_id": CHAT, "file": file, "caption": ""})
        program["validate"]({"scope": "global", "account_ref": REF, "chat_id": CHAT, "text": TEXT})
        for mixed in ({"scope": "global", "account_ref": REF, "chat_id": CHAT, "text": TEXT, "caption": ""},
                      {"scope": "global", "account_ref": REF, "chat_id": CHAT, "file": file},
                      {"scope": "global", "account_ref": REF, "chat_id": CHAT, "file": {**file, "sha256": "Z" * 64},
                       "caption": ""},
                      {"scope": "global", "account_ref": REF, "chat_id": CHAT, "file": {**file, "kind": "sticker"},
                       "caption": ""},
                      {"scope": "global", "account_ref": REF, "chat_id": CHAT, "file": file, "caption": "", "text": TEXT}):
            with self.subTest(mixed=list(mixed)), self.assertRaises(DomainError) as raised:
                program["validate"](mixed)
            self.assertEqual(raised.exception.code, "validation_error")

    def test_the_worker_identity_and_the_queue_are_the_ones_setup_registers(self):
        env = FileEnv(self)
        program = next(item for item in env.rt.programs if item.id == "whatsapp.send")
        self.assertEqual((program.version, program.background_queue, program.routine_allowed, program.external,
                          tuple(program.scope_kinds)), (1, "whatsapp", False, True, ("global",)))
        # A file send may wait 260 s on the client side, so the job's own limit has to be longer than that.
        self.assertEqual(program.timeout_seconds, 300)
        self.assertTrue(callable(program.recover))
        self.assertEqual(env.rt.programs.get("whatsapp.send")["digest"], program.definition["digest"])


class FingerprintTest(unittest.TestCase):
    def test_the_two_vectors_of_the_plan(self):
        self.assertEqual(media_fingerprint("15551234567@s.whatsapp.net", "image", "a" * 64, "photo <1>.jpg", "image/jpeg",
                                           "Look & see"),
                         "b74809fcfb049f261682be5907ce7e24bdd06f5ce25d364bb8524bd2fa6718ea")
        self.assertEqual(media_fingerprint("123-456@g.us", "voice", "0123456789abcdef" * 4, "note.ogg",
                                           "audio/ogg; codecs=opus", ""),
                         "2f153fdc34920686ec10f42ea1dffccd15dd9a36d3fce4e26e534460a1ed179d")

    def test_a_receipt_for_another_fingerprint_is_refused(self):
        from qorqut_whatsapp.client import check_receipt
        bind = dict(request_id="qorqut-job-1", chat_id=CHAT, account_ref=REF,
                    fingerprint=media_fingerprint(CHAT, "document", FILE_SHA, "report.txt", "text/plain", CAPTION))
        receipt = {"request_id": "qorqut-job-1", "chat_id": CHAT, "account_ref": REF, "state": "accepted",
                   "message_id": "M1", "sent_at": 1, "fingerprint": bind["fingerprint"]}
        self.assertEqual(check_receipt(receipt, **bind)["state"], "accepted")
        other = {**receipt, "fingerprint": media_fingerprint(CHAT, "document", FILE_SHA, "report.txt", "text/plain", "")}
        with self.assertRaises(DomainError):
            check_receipt(other, **bind)


class PolicyTest(unittest.TestCase):
    RULE = staticmethod(lambda overrides, defaults=None, role="ordubashy", scope="global": policy(
        OPERATION, defaults or {}, overrides, None, role_id=role, scope=scope, resolve=None))

    def test_the_file_tool_follows_the_message_grant_and_can_be_denied_on_its_own(self):
        self.assertEqual(self.RULE({TEXT_OPERATION: "signoff"}).mode, "signoff")
        self.assertEqual(self.RULE({TEXT_OPERATION: "allow"}).mode, "signoff")
        self.assertEqual(self.RULE({TEXT_OPERATION: "signoff", OPERATION: "deny"}).mode, "deny")
        self.assertEqual(self.RULE({TEXT_OPERATION: "deny", OPERATION: "signoff"}).mode, "signoff")
        self.assertEqual(self.RULE({}).mode, "deny")
        self.assertEqual(self.RULE({}, defaults={TEXT_OPERATION: "signoff"}).mode, "signoff")
        self.assertEqual(self.RULE({TEXT_OPERATION: "signoff"}, role="session").mode, "deny")
        self.assertEqual(self.RULE({TEXT_OPERATION: "signoff"}, scope="project").mode, "deny")

    def test_the_real_tool_listing_lists_the_file_tool_with_the_message_grant_only(self):
        env = FileEnv(self, granted=False)
        registry = env.rt.application.registry
        registry.extension_policy_rules = {TEXT_OPERATION: policy, OPERATION: policy, READ: read_policy,
                                           media.OPERATION: media.policy}
        registry.extension_global_discovery = frozenset({TEXT_OPERATION, OPERATION})

        def offered(overrides):
            profile = NS(data={"tool_policy": {"overrides": overrides}, "plugins": [], "role": {"id": "ordubashy"}},
                         revision=1, scope=NS(global_capabilities={"read_global_context"}))
            return {tool["canonical_operation"]: tool for tool in effective_tool_policy(
                profile, NS(manifest={"default_tool_policy": {}}, ref="ordubashy"), registry)}
        granted = offered({TEXT_OPERATION: "signoff"})[OPERATION]
        self.assertTrue(granted["available"])
        self.assertEqual(granted["effective_mode"], "signoff")
        denied = offered({TEXT_OPERATION: "signoff", OPERATION: "deny"})[OPERATION]
        self.assertFalse(denied["available"])
        self.assertEqual(denied["denial_reason"], "policy_denied")
        ungranted = offered({})[OPERATION]
        self.assertFalse(ungranted["available"])
        self.assertEqual(ungranted["denial_reason"], "policy_denied")


if __name__ == "__main__":
    unittest.main()