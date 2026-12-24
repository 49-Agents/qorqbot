"""``whatsapp_media``: opening one WhatsApp file for the configured Ordubashy.

A fake helper (a small HTTP server on a temporary Unix socket) and a fake OpenRouter stand in for WhatsApp and OpenRouter;
nothing contacts either. Every id, file name and file content here is made up."""
from contextlib import closing
from dataclasses import replace
import http.server
import json
import os
from pathlib import Path
import shutil
import socketserver
import sqlite3
import stat
import sys
import tempfile
import threading
from types import SimpleNamespace as NS
import unittest
from urllib.parse import parse_qs, quote, urlsplit

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationContext, InvocationOptions, Principal, plain
from qorqut_system import private_files
from qorqut.extension_contacts import ContactTimes

from whatsapp_runtime import READ  # noqa: E402,F401  (puts the extension's package first on the import path)
from qorqut_whatsapp import binding, media  # noqa: E402
from qorqut_whatsapp.extension import create  # noqa: E402
from qorqut_whatsapp.operations import NOT_SET_UP as SEND_NOT_SET_UP, WhatsAppSendOperations  # noqa: E402

AGENT = "6f0d8a52-3f4e-4f43-9a0e-2a1f6c1c9b01"
CHAT = "15550000001@s.whatsapp.net"
MESSAGE = "3EB0A1B2C3D4E5F60718"
SECRETS = ("15550000001", "3EB0A1B2C3D4E5F60718", "salary-plan", "PIXELS")
STATUSES = {"somethingelse": 400, "invalid": 400, "not_found": 404, "hidden": 403, "no_media": 422, "no_details": 422, "too_large": 413,
            "gone": 410, "unavailable": 503}


class FakeHelper:
    """The helper's /media route, answering from a table; it records every request it gets."""

    def __init__(self, socket_path):
        self.items, self.calls = {}, []
        helper = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def refuse(self, reason):
                body = json.dumps({"reason": reason}).encode()
                self.send_response(STATUSES[reason])
                self.send_header("Content-Type", "application/json")
                self.send_header("X-WhatsApp-Reason", reason)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def answer(self):
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                key = (query.get("chat_id", [""])[0], query.get("id", [""])[0])
                helper.calls.append((self.command, *key))
                item = helper.items.get(key)
                if url.path != "/media" or item is None:
                    return self.refuse("not_found")
                if item.get("probe_reason"):
                    return self.refuse(item["probe_reason"])
                if self.command == "GET" and item.get("download_reason"):
                    return self.refuse(item["download_reason"])
                self.send_response(200)
                headers = {"Content-Type": item.get("mime", "image/jpeg"), "X-WhatsApp-Kind": item["kind"]}
                if item.get("name"):
                    headers["X-WhatsApp-File-Name"] = quote(item["name"], safe="")
                if item.get("voice"):
                    headers["X-WhatsApp-Voice"] = "1"
                headers.update(item.get("extra_headers", {}))
                for name, value in headers.items():
                    self.send_header(name, value)
                if self.command == "HEAD":
                    if item.get("size") is not None:
                        self.send_header("Content-Length", str(item["size"]))
                    self.end_headers()
                    return
                self.send_header("Content-Length", str(len(item["data"])))
                self.end_headers()
                self.wfile.write(item["data"])

            do_GET = do_HEAD = answer

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.server = Server(str(socket_path), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def add(self, chat, message, kind="image", data=b"PIXELS", size="data", **fields):
        self.items[(chat, message)] = {"kind": kind, "data": data, "size": len(data) if size == "data" else size, **fields}

    def downloads(self):
        return [call for call in self.calls if call[0] == "GET"]

    def stop(self):
        if self.thread.is_alive():
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(5)


class FakeOpenRouter:
    """The loaded OpenRouter extension: it has ``transcribe`` and nothing else the media read uses."""

    def __init__(self, text="hello from the voice note", error=None):
        self.text, self.error, self.calls = text, error, []

    def transcribe(self, audio, media_type, language=None):
        self.calls.append((audio, media_type))
        if self.error is not None:
            raise self.error
        return {"text": self.text, "cost_usd": 0.001}


class FakeRegistry:
    """The extension registry as the media read asks it: ``code`` holds each loaded contract extension's instance, and ``get``
    answers an installed extension's entry, whose ``status`` is ``ready`` once it is set up and in order."""

    def __init__(self, router=None, status="ready"):
        self.code = {} if router is None else {"openrouter": NS(extension=router)}
        self.status, self.asked = status, []

    def get(self, ext_id, *, connection=None):
        self.asked.append((ext_id, connection is not None))
        if ext_id not in self.code:
            raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
        return NS(id=ext_id, status=self.status)


def write_binding(root, agent_id, version=1):
    binary = root / "runtime" / "connectors" / binding.NAME / ("a" * 40) / binding.NAME
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"#!/bin/sh\n")
    value = {"version": 1, "agent_id": agent_id, "binary": str(binary), "sha256": "0" * 64, "socket": str(binding.socket_path(root))}
    if version == 2:
        value.update(version=2, managed_send={"socket": str(binding.send_socket_path(root)),
                     "secret_file": str(binding.send_secret_path(root)), "account_ref": "cd" * 32})
    path = binding.root_binding(root)
    binding.make_private(root)     # the private chain an installation has, each level 0700 whatever the process's umask
    path.write_text(json.dumps(value))
    path.chmod(0o600)


def link_phone(root):
    data = binding.data_path(root)
    private_files.make_private_directory(data, parents=True)
    with closing(sqlite3.connect(data / "session.sqlite3")) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS whatsmeow_device (jid TEXT PRIMARY KEY)")
        connection.execute("INSERT OR IGNORE INTO whatsmeow_device VALUES ('device')")
        connection.commit()


class Base(unittest.TestCase):
    """A real operations store with the owner, Ordubashy and a worker, real instance paths and a bound reader."""
    version = 1

    def setUp(self):
        from private_thread_runtime import build_runtime
        from qorqut.instance_paths import InstancePaths
        # A Unix socket path is short-limited, so the instance lives directly under the temporary folder.
        self.folder = Path(tempfile.mkdtemp(prefix="wm", dir="/tmp" if sys.platform != "win32" else None)).resolve()
        self.addCleanup(shutil.rmtree, self.folder, True)
        (self.folder / "db").mkdir()
        self.runtime = build_runtime(self.folder / "db")
        self.addCleanup(self.runtime.database.close)
        self.root = self.folder / "i"
        private_files.make_private_directory(self.root / "operations", parents=True)
        self.runtime.paths = InstancePaths(self.root, {})
        self.openrouter = FakeOpenRouter()
        self.runtime.extension_registry = FakeRegistry(self.openrouter)
        self.agent = self.runtime.coordinator.principal_id
        write_binding(self.root, self.agent, self.version)
        link_phone(self.root)
        socket_path = binding.socket_path(self.root)
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.helper = FakeHelper(socket_path)
        self.addCleanup(self.helper.stop)
        self.ops = media.WhatsAppMediaOperations(self.runtime)

    def call(self, ctx=None, chat=CHAT, message=MESSAGE, ops=None):
        with self.runtime.database.read() as uow:
            return (ops or self.ops).read(ctx or self.runtime.coordinator, {"chat_id": chat, "message_id": message}, None, uow)

    def refused(self, *args, **kwargs):
        with self.assertRaises(DomainError) as caught:
            self.call(*args, **kwargs)
        return caught.exception

    def downloads_folder(self, chat=CHAT):
        return self.root / "operations" / "agents" / self.agent / "downloads" / "whatsapp" / chat

    def files(self):
        """Every file saved for the agent, and any temporary file left behind."""
        return sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*")
                      if path.is_file() and ("downloads" in path.parts or path.name.startswith(".incoming")))


class OpenFileTest(Base):
    def test_an_image_is_saved_privately_and_reused(self):
        self.helper.add(CHAT, MESSAGE, mime="image/jpeg")
        answer = self.call()
        path = self.downloads_folder() / (MESSAGE + ".jpg")
        self.assertEqual(answer, {"kind": "image", "mime_type": "image/jpeg", "size": 6, "path": str(path),
                                  "reference": f"[{MESSAGE}.jpg](<{path}>)"})
        self.assertEqual(path.read_bytes(), b"PIXELS")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for folder in (path.parent, path.parent.parent, path.parent.parent.parent):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700, folder)
        self.assertEqual([call[0] for call in self.helper.calls], ["HEAD", "GET"])
        # The second open finds a file of the indexed size: WhatsApp is not asked for it again.
        self.assertEqual(self.call(), answer)
        self.assertEqual([call[0] for call in self.helper.calls], ["HEAD", "GET", "HEAD"])
        self.assertEqual(os.listdir(path.parent), [MESSAGE + ".jpg"])

    def test_a_file_of_the_wrong_size_is_downloaded_again(self):
        self.helper.add(CHAT, MESSAGE)
        path = Path(self.call()["path"])
        path.write_bytes(b"cut")
        self.assertEqual(self.call()["size"], 6)
        self.assertEqual((path.read_bytes(), len(self.helper.downloads())), (b"PIXELS", 2))
        # A file whose indexed length is unknown cannot be matched by size, so it is downloaded each time.
        self.helper.add(CHAT, "NOSIZE", size=None)
        self.call(message="NOSIZE")
        self.call(message="NOSIZE")
        self.assertEqual(len([call for call in self.helper.downloads() if call[2] == "NOSIZE"]), 2)

    def test_a_document_keeps_its_own_sanitised_name(self):
        self.helper.add(CHAT, MESSAGE, kind="document", mime="application/pdf", name="Q3 plan.pdf")
        answer = self.call()
        path = self.downloads_folder() / (MESSAGE + "-Q3 plan.pdf")
        self.assertEqual((answer["path"], answer["file_name"], answer["kind"]), (str(path), "Q3 plan.pdf", "document"))
        self.assertEqual(answer["reference"], f"[{MESSAGE}-Q3 plan.pdf](<{path}>)")
        self.assertTrue(path.is_file())
        self.assertNotIn("voice", answer)
        self.assertNotIn("transcript", answer)

    def test_a_video_is_never_transcribed(self):
        self.helper.add(CHAT, MESSAGE, kind="video", mime="video/mp4", data=b"FRAMES")
        answer = self.call()
        self.assertEqual((answer["kind"], answer["path"].endswith(".mp4")), ("video", True))
        self.assertTrue({"transcript", "transcript_note"}.isdisjoint(answer))
        self.assertEqual(self.openrouter.calls, [])

    def test_a_voice_note_is_transcribed_once_and_reused(self):
        self.helper.add(CHAT, MESSAGE, kind="audio", mime="audio/ogg; codecs=opus", voice=True, data=b"OPUS")
        answer = self.call()
        path = self.downloads_folder() / (MESSAGE + ".ogg")
        self.assertEqual(answer["transcript"], "hello from the voice note")
        self.assertEqual((answer["voice"], answer["path"], answer["mime_type"]), (True, str(path), "audio/ogg; codecs=opus"))
        # WhatsApp's own type has a parameter; OpenRouter is asked with the base type.
        self.assertEqual(self.openrouter.calls, [(b"OPUS", "audio/ogg")])
        transcript = Path(str(path) + ".transcript.txt")
        self.assertEqual(transcript.read_text(), "hello from the voice note")
        self.assertEqual(stat.S_IMODE(transcript.stat().st_mode), 0o600)
        self.assertEqual(self.call(), answer)
        self.assertEqual(len(self.openrouter.calls), 1, "no second charge")
        self.assertEqual(len(self.helper.downloads()), 1, "no second download")

    def test_without_openrouter_the_file_still_opens_with_a_note(self):
        self.helper.add(CHAT, MESSAGE, kind="audio", mime="audio/mpeg", data=b"MP3")
        for label, registry, note in (
                ("not installed", FakeRegistry(), "not_connected"),
                ("not set up", FakeRegistry(FakeOpenRouter(), status="not_set_up"), "not_connected"),
                ("needs attention", FakeRegistry(FakeOpenRouter(), status="needs_attention"), "not_connected"),
                ("unsupported type", FakeRegistry(FakeOpenRouter(error=DomainError("validation_error", "This kind of recording is not supported"))),
                 "unsupported"),
                ("refused or down", FakeRegistry(FakeOpenRouter(error=DomainError("operation_unavailable", "OpenRouter could not be reached"))),
                 "failed"),
                ("crash", FakeRegistry(FakeOpenRouter(error=RuntimeError("secret upstream text"))), "failed"),
                ("no text", FakeRegistry(NS(transcribe=lambda audio, media_type: {"cost_usd": 0})), "failed")):
            with self.subTest(label):
                self.runtime.extension_registry = registry
                answer = self.call()
                self.assertEqual(answer["transcript_note"], media.TRANSCRIPT_NOTES[note])
                self.assertNotIn("transcript", answer)
                self.assertEqual(Path(answer["path"]).read_bytes(), b"MP3")
                self.assertFalse(Path(answer["path"] + ".transcript.txt").exists())
        self.assertIn("connect OpenRouter in Settings, Connections", media.TRANSCRIPT_NOTES["not_connected"])
        # Once OpenRouter is ready, the file saved earlier is read back and transcribed: it is not downloaded again.
        working = FakeOpenRouter(text="now it works")
        self.runtime.extension_registry = FakeRegistry(working)
        downloads = len(self.helper.downloads())
        self.assertEqual(self.call()["transcript"], "now it works")
        self.assertEqual((working.calls, len(self.helper.downloads())), ([(b"MP3", "audio/mpeg")], downloads))

    def test_openrouter_is_found_in_the_registry_and_its_status_is_read_on_the_callers_connection(self):
        self.helper.add(CHAT, MESSAGE, kind="audio", mime="audio/ogg", data=b"OPUS")
        self.assertEqual(self.call()["transcript"], "hello from the voice note")
        self.assertEqual(self.runtime.extension_registry.asked, [("openrouter", True)])
        # A runtime that has no registry (nothing is installed) is the same as OpenRouter not being there.
        self.runtime.extension_registry = None
        shutil.rmtree(self.downloads_folder())
        self.assertEqual(self.call()["transcript_note"], media.TRANSCRIPT_NOTES["not_connected"])

    def test_an_empty_transcript_is_kept_and_not_asked_for_again(self):
        self.helper.add(CHAT, MESSAGE, kind="audio", mime="audio/ogg", data=b"HUSH")
        self.openrouter.text = "  "
        self.assertEqual(self.call()["transcript"], "")
        self.assertEqual(self.call()["transcript"], "")
        self.assertEqual(len(self.openrouter.calls), 1)

    def test_ids_and_names_cannot_leave_the_downloads_folder(self):
        hostile = [("../../x", "../../../escape"), ("a/b", "c/d"), (".hidden", ".."), ("/abs", "/etc/passwd"),
                   ("chat\x00nul", "id\nline"), ("x" * 200, "y" * 200)]
        for chat, message in hostile:
            self.helper.add(chat, message, kind="document", name="../../../etc/passwd\x00.pdf", mime="application/pdf")
            answer = self.call(chat=chat, message=message)
            path = Path(answer["path"])
            self.assertEqual(path.resolve(), path)
            self.assertIn((self.root / "operations" / "agents" / self.agent / "downloads" / "whatsapp").resolve(), path.parents)
            self.assertTrue(path.is_file(), (chat, message))
            self.assertTrue(len(path.name.encode()) <= 255 and "/" not in path.name)
        # Nothing was written anywhere but the agent's own downloads, and no temporary file was left behind.
        operations = self.root / "operations"
        self.assertEqual([p for p in operations.rglob("*") if p.is_file() and "downloads" not in p.parts], [])
        self.assertEqual(list(self.root.rglob(".incoming*")), [])
        self.assertEqual(media.part("../../x")[:1], "~")
        self.assertNotEqual(media.part("a/b"), media.part("a_b"))
        self.assertEqual(media.part(CHAT), CHAT)
        for name in ("../../etc/passwd", "a/b\\c", "..", "", "   ", "x" * 500, "é" * 500, "nul\x00", "con:"):
            cleaned = media.document_name(name)
            self.assertTrue(cleaned and not cleaned.startswith(".") and len(cleaned.encode()) <= 120, name)
            self.assertFalse(set(cleaned) & set("/\\\x00:"), name)

    def test_every_refusal_has_its_fixed_text_and_names_nothing(self):
        expected = {
            "not_found": ("not_found", None),
            "hidden": ("forbidden", "This is a view-once or disappearing message. Its content is never shown here; tell the owner it is "
                                    "there and that it can only be seen on the phone."),
            "no_media": ("validation_error", None),
            "no_details": ("operation_unavailable", "This message arrived before WhatsApp files could be opened here; it can only be "
                                                    "seen on the phone.\nUse whatsapp_read action sent with this chat_id and kind to find a reusable copy."),
            "too_large": ("payload_too_large", "This file is over 25 MiB and is not downloaded."),
            "gone": ("file_unavailable", "WhatsApp no longer has this file; it can only be seen on the phone."),
            "unavailable": ("operation_unavailable", media.UNAVAILABLE),
        }
        probe_only = {"not_found", "hidden", "no_media", "no_details"}      # decided from the index, before any download
        download_only = {"gone"}                                          # WhatsApp itself no longer has the file
        for reason, (code, text) in expected.items():
            for stage in ("probe_reason", "download_reason"):
                if reason in (probe_only if stage == "download_reason" else download_only):
                    continue
                with self.subTest(reason=reason, stage=stage):
                    self.helper.add(CHAT, MESSAGE, name="salary-plan.pdf", **{stage: reason})
                    problem = self.refused()
                    self.assertEqual(problem.code, code)
                    if text is not None:
                        self.assertEqual(str(problem), text)
                    for secret in SECRETS:
                        self.assertNotIn(secret, str(problem))
                    self.assertEqual(self.files(), [])
        self.assertEqual(self.refused(message="MISSING").code, "not_found")
        # A message that is not downloadable is never fetched after the probe refused it.
        self.helper.add(CHAT, MESSAGE, probe_reason="hidden")
        self.helper.calls.clear()
        self.refused()
        self.assertEqual(self.helper.calls, [("HEAD", CHAT, MESSAGE)])

    def test_a_helper_that_says_something_odd_is_not_believed(self):
        for label, fields in (("unknown kind", {"kind": "sticker"}), ("bad length", {"size": "12x"}),
                              ("unknown reason", {"probe_reason": "somethingelse"})):
            with self.subTest(label):
                self.helper.add(CHAT, MESSAGE, **fields)
                self.assertEqual(self.refused().code, "external_result_invalid")
        self.assertEqual(self.files(), [])

    def test_a_download_over_the_limit_is_refused(self):
        self.helper.add(CHAT, MESSAGE, size=10, data=b"x" * (media.MAX_BYTES + 1))
        self.assertEqual(self.refused().code, "payload_too_large")
        self.assertEqual(self.files(), [])

    def test_the_ids_are_checked(self):
        for chat, message in (("", MESSAGE), (CHAT, ""), ("c" * 257, MESSAGE), (CHAT, "m" * 257), (None, MESSAGE), (CHAT, 5)):
            with self.subTest(chat=str(chat)[:5], message=str(message)[:5]):
                problem = self.refused(chat=chat, message=message)
                self.assertEqual((problem.code, str(problem)), ("validation_error", media.INVALID_IDS))
        self.assertEqual(self.helper.calls, [])


class AccessTest(Base):
    def rebind(self, agent, version=1):
        shutil.rmtree(self.root / "runtime")
        binding.root_binding(self.root).unlink()
        write_binding(self.root, agent, version)

    def setUp(self):
        super().setUp()
        self.helper.add(CHAT, MESSAGE)
        self.loose = media.WhatsAppMediaOperations(NS(application=NS(current_context=lambda ctx, uow: ctx), paths=self.runtime.paths,
                                                     extension_registry=None))

    def test_only_the_bound_ordubashy_in_person_may_open_a_file(self):
        self.assertTrue(self.call()["path"])
        self.helper.calls.clear()
        agent = self.runtime.coordinator
        refusals = (("owner", self.runtime.owner, self.ops), ("other agent", self.runtime.worker, self.ops),
                    ("project scope", replace(agent, project_id="0b9a3c1e-5d2f-4a7b-8c6d-1e2f3a4b5c6d"), self.loose),
                    ("a human with the agent's id", InvocationContext(Principal(self.agent, "human"), source="dashboard"), self.loose))
        for label, ctx, ops in refusals:
            with self.subTest(label):
                problem = self.refused(ctx, ops=ops)
                self.assertEqual(problem.code, "forbidden")
                self.assertEqual(str(problem), "Opening personal WhatsApp files is limited to the configured Global Ordubashy")
        self.assertEqual(self.helper.calls, [], "a refused caller reaches nothing")

    def test_the_binding_names_the_agent_and_it_must_still_be_active(self):
        self.rebind(self.runtime.worker.principal_id)
        self.assertEqual(self.refused().code, "forbidden", "Ordubashy is not the agent this binding names")
        self.rebind(self.agent)
        self.assertTrue(self.call()["path"])
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET status='inactive', profile_json=json_set(profile_json,'$.status','inactive') "
                                   "WHERE agent_id=?", (self.agent,))
        self.assertEqual(self.refused(ops=self.loose).code, "forbidden")
        self.assertEqual(self.refused().code, "inactive_agent", "the engine's own context check stops an inactive agent first")

    def test_it_works_on_a_read_only_and_on_a_managed_send_binding(self):
        for version in (1, 2):
            with self.subTest(version=version):
                self.rebind(self.agent, version)
                self.assertTrue(self.call()["path"])

    def test_without_a_binding_or_a_linked_phone_it_is_not_set_up(self):
        (binding.data_path(self.root) / "session.sqlite3").unlink()
        for label in ("phone not linked", "no binding"):
            with self.subTest(label):
                if label == "no binding":
                    binding.root_binding(self.root).unlink()
                problem = self.refused()
                self.assertEqual((problem.code, str(problem)), ("operation_unavailable", media.NOT_SET_UP))
                self.assertEqual(media.NOT_SET_UP, SEND_NOT_SET_UP, "one sentence for the whole package")
                self.assertNotIn("whatsapp_setup", media.NOT_SET_UP)
                self.assertNotIn("send", str(problem).lower())
        self.assertEqual(self.helper.calls, [])

    def test_a_linked_phone_whose_reader_is_not_running_is_unavailable(self):
        self.helper.stop()
        problem = self.refused()
        self.assertEqual((problem.code, str(problem)), ("operation_unavailable", media.UNAVAILABLE))

    def test_the_send_operation_keeps_its_own_rule_and_texts(self):
        send = WhatsAppSendOperations(self.runtime.application, self.runtime.paths, NS())
        with self.runtime.database.read() as uow:
            self.assertEqual(send.bound_agent(uow), None, "a read-only binding has no managed-send settings")
            with self.assertRaises(DomainError) as caught:
                send._access(self.runtime.coordinator, uow)
            self.assertEqual((caught.exception.code, str(caught.exception)), ("operation_unavailable", SEND_NOT_SET_UP))
        self.rebind(self.agent, 2)
        with self.runtime.database.read() as uow:
            self.assertEqual(send.bound_agent(uow), self.agent)
            self.assertEqual(send._access(self.runtime.coordinator, uow)["agent_id"], self.agent)
            for ctx in (self.runtime.worker, self.runtime.owner):
                with self.assertRaises(DomainError) as caught:
                    send._access(ctx, uow)
                self.assertEqual((caught.exception.code, str(caught.exception)),
                                 ("forbidden", "Personal WhatsApp sending is limited to the configured Global Ordubashy"))


class RegistrationTest(Base):
    def test_the_engine_runs_it_for_ordubashy_only(self):
        from qorqut.composition.catalog import builtin_registry
        from qorqut.composition.policy import resolve_operation_policy
        from qorqut.extensions import ExtensionSet
        from qorqut_operations.background import ProgramRegistry
        self.ops.register(self.runtime.application.registry)
        self.helper.add(CHAT, MESSAGE)

        def invoke(ctx, **arguments):
            return self.runtime.application.invoke(ctx, media.OPERATION, arguments, InvocationOptions())
        result = invoke(self.runtime.coordinator, chat_id=CHAT, message_id=MESSAGE)
        self.assertEqual((result.status, plain(result.data)["kind"]), ("ok", "image"))
        for ctx in (self.runtime.worker, self.runtime.owner):
            refused = invoke(ctx, chat_id=CHAT, message_id=MESSAGE)
            self.assertEqual((refused.status, plain(refused.error)["code"]), ("error", "forbidden"))
        self.assertEqual(plain(invoke(self.runtime.coordinator, chat_id=CHAT).error)["code"], "validation_error")
        self.assertEqual(plain(invoke(self.runtime.coordinator, chat_id=CHAT, message_id=MESSAGE, extra=1).error)["code"], "validation_error")

        extension = create()
        registry = builtin_registry(ExtensionSet((extension,)))
        extension.install(NS(paths=NS(instance_root=self.root), registry=registry, programs=ProgramRegistry(),
                             application=NS(database=None), contact_times=ContactTimes(None)))
        descriptor = registry.get(media.OPERATION)
        self.assertEqual((descriptor.effect_kind, descriptor.supports_signoff, set(descriptor.exposure), set(descriptor.scope_kinds)),
                         ("read", False, {"mcp"}, {"global"}))
        self.assertTrue(descriptor.description.startswith("Open one WhatsApp image, voice note, audio file, video or document"))
        self.assertIn("25 MiB", descriptor.description)
        self.assertEqual(set(descriptor.input_schema["required"]), {"chat_id", "message_id"})
        def mode(role, scope="global", overrides=None):
            return resolve_operation_policy(media.OPERATION, {}, overrides or {}, registry, role_id=role, scope=scope).mode
        for role, expected in (("ordubashy", "allow"), ("session", "deny"), ("learning-applier", "deny")):
            self.assertEqual(mode(role), expected, role)
        # Tool discovery evaluates the project rule first: it must allow Ordubashy or the tool is never listed for him.
        self.assertEqual(mode("ordubashy", scope="project"), "allow")
        self.assertEqual(mode("session", scope="project"), "deny")
        self.assertEqual(mode("ordubashy", overrides={media.OPERATION: "deny"}), "deny")
        self.assertEqual(mode("session", overrides={media.OPERATION: "allow"}), "deny")


class TextsTest(unittest.TestCase):
    def test_the_tool_texts_are_declared_in_the_library_and_indexed(self):
        from importlib.resources import files
        from qorqut_agentic.behavior import tool_help
        keys = ("media-open-one-whatsapp-image-voice-note-audio-file", "media-the-id-of-the-message-to-open-from")
        defaults = tool_help.defaults()
        for key in keys:
            self.assertIn(key, defaults)
        index = json.loads(files("qorqut_agentic").joinpath("resources/defaults/operations/tool-instructions/index.json").read_bytes())
        source = Path(media.__file__).read_text().split("\n")
        for key in keys:
            entries = [entry for entry in index["entries"] if entry["id"] == key]
            self.assertEqual(len(entries), 1, key)
            self.assertTrue(entries[0]["source"].endswith("qorqut_whatsapp/media.py"))
            self.assertIn(f"instruction_text('{key}')", source[entries[0]["line"] - 1], key)
        # The shipped library accepts the new keys and projects the description.
        body = files("qorqut_agentic").joinpath("resources/defaults/operations/tool-instructions/messages.json").read_bytes()
        projected = tool_help.ToolInstructions(body).description(media.DESCRIPTION)
        self.assertEqual(projected, media.DESCRIPTION)
        for text in (media.DESCRIPTION, defaults[keys[1]]):
            self.assertNotIn("/home", text)

    def test_the_guidance_says_how_media_works(self):
        from importlib.resources import files
        text = files("qorqut_agentic").joinpath("resources/defaults/operations/source-instructions/whatsapp/qorqut_whatsapp/guidance.md").read_text()
        self.assertNotIn("not downloaded. Message", " ".join(text.split()))
        for fragment in ("`whatsapp_media`", "nothing is downloaded until you open it", "25 MiB", "`ephemeral_or_view_once`", "can only be seen on the phone"):
            self.assertIn(fragment, " ".join(text.split()))


if __name__ == "__main__":
    unittest.main()
