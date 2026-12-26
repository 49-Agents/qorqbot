"""Incoming Telegram media through the real store and a stand-in provider."""

import json
from pathlib import Path
import stat
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from qorqut_operations.application.engine import Application
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.storage.database import Database
from qorqut.composition.assembly import host_assembly
from qorqut.extensions import ExtensionSet
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut_system import private_files
from qorqut_telegram import store
from qorqut_telegram.api import HttpBotApi, TELEGRAM_DOWNLOAD_LIMIT, TelegramApiError
from qorqut_telegram.bridge import DEFAULT_STOP_TIMEOUT, TelegramBridge
from qorqut_telegram.config import ChatBinding, Secret, TelegramConfig
from telegram_store import StoredTelegram
from qorqut_telegram.inbound_media import AUDIO_TYPES, Downloads
from qorqut_telegram.normalize import normalize_update
from qorqut_telegram.poller import poll_once

NOW = "2026-11-01T09:00:00.000000Z"
PAST = "2026-11-01T08:00:00.000000Z"
LATER = "2026-11-01T10:00:00.000000Z"


def attachment(**values):
    return {"file_id": "file-1", "file_unique_id": "unique-1", **values}


def update(kind=None, value=None, *, update_id=1, chat_id=101, actor_id=123, sent_at=NOW, text=None, **extra):
    message = {"message_id": update_id + 10, "chat": {"id": chat_id, "type": "private"},
               "from": {"id": actor_id, "is_bot": False}, "date": int(store.parse(sent_at).timestamp()), **extra}
    if kind:
        message[kind] = value
    if text is not None:
        message["caption" if kind else "text"] = text
    return {"update_id": update_id, "message": message}


class FakeApi:
    def __init__(self):
        self.updates, self.calls = [], []
        self.data = b"file bytes"
        self.get_error = self.download_error = None

    def get_updates(self, offset, timeout):
        return self.updates

    def get_file(self, file_id):
        self.calls.append(("get_file", file_id))
        if self.get_error:
            raise self.get_error
        return {"file_path": "files/test.bin", "file_size": len(self.data)}

    def download_file(self, path, limit):
        self.calls.append(("download_file", path, limit))
        if self.download_error:
            raise self.download_error
        return self.data


class FakeRouter:
    def __init__(self, text="heard words", status="connected", error=None):
        self.text, self.state, self.error = text, status, error
        self.calls = []

    def status(self):
        return self.state

    def transcribe(self, data, mime):
        self.calls.append((data, mime))
        if self.error:
            raise self.error
        return {"text": self.text}


class FakeRegistry:
    """The contract registry as the host holds it: the loaded extension by id, and an entry whose ``status`` says whether
    the extension is set up. ``None`` router means OpenRouter is not loaded at all."""

    def __init__(self, router=None, status="ready"):
        self.code = {} if router is None else {"openrouter": NS(extension=router)}
        self.state, self.connections = status, []

    def get(self, extension_id, *, connection):
        self.connections.append(connection)
        return NS(status=self.state)


def with_router(bridge, router, status="ready"):
    bridge.runtime.extension_registry = FakeRegistry(router, status)
    return bridge.runtime.extension_registry


class MediaFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.database = Database(self.root / "operations.sqlite",
                                 assembly=host_assembly(ChangeFeed(), ExtensionSet((StoredTelegram(),)))).initialize_target()
        self.addCleanup(self.database.close)
        self.owner, self.agent, self.installation = new_id(), new_id(), new_id()
        with self.database.transaction() as uow:
            for identity, kind in ((self.owner, "human"), (self.agent, "agent")):
                uow.repository("principals").insert({"id": identity, "kind": kind, "display_name": kind})
            uow.repository("installation").insert({"id": "service", "installation_id": self.installation,
                "owner_principal_id": self.owner, "management_coordinator_id": self.agent})
            uow.repository("agent_profiles", project_id=None).insert({"agent_id": self.agent, "principal_id": self.agent,
                "name": "ordubashy", "workspace": "agent", "status": "active",
                "profile_json": {"name": "ordubashy", "status": "active", "role": {"id": "ordubashy"},
                                 "runtime": "test", "scope": {"kind": "ecosystem", "global_capabilities": ["read_global_context"]}}})
        private_files.make_private_directory(self.root / "instance" / "operations", parents=True)
        self.paths = InstancePaths(self.root / "instance", {})
        self.router = FakeRouter()
        application = NS(writer_admission=None, ensure_writes_open=Application.ensure_writes_open)
        runtime = NS(database=self.database, application=application, paths=self.paths,
                    extension_registry=FakeRegistry(self.router))
        self.bridge = TelegramBridge(runtime, state_dir=self.root, clock=lambda: store.parse(NOW))
        self.chat = ChatBinding("ordubashy", 101, "private", self.agent)
        self.signoffs = ChatBinding("signoffs", 102, "private")
        self.config = TelegramConfig(enabled=True, bot_id=10, installation_id=self.installation,
            owner_principal_id=self.owner, owner_telegram_user_id=123, activation_at=PAST, chats=(self.chat, self.signoffs))
        self.binding = {"generation": 1, "fingerprint": self.config.binding_fingerprint(),
                        "owner": self.owner, "installation": self.installation}
        with self.database.transaction() as uow:
            store.ensure_state(uow, self.config, {"installation_id": self.installation, "owner_principal_id": self.owner}, now=PAST)
        self.bridge.config = self.config
        self.bridge.current_config = lambda: self.config
        self.bridge.check_binding = lambda uow: dict(self.binding)
        self.api = self.bridge.api = FakeApi()

    @property
    def folder(self):
        return self.paths.agent_workspace(self.agent) / "downloads" / "telegram" / str(self.chat.chat_id)

    def read(self, sql, *args):
        with self.database.read() as uow:
            return [dict(row) for row in uow.connection.execute(sql, args)]

    def run_updates(self, *updates):
        self.api.updates = list(updates)
        self.assertEqual(poll_once(self.bridge), 0.0)

    def messages(self):
        return self.read("SELECT * FROM agent_messages ORDER BY rowid")

    def notices(self):
        return self.read("SELECT * FROM telegram_messages WHERE purpose='notice' ORDER BY rowid")

    def request(self):
        with self.database.transaction() as uow:
            return store.insert_message(uow, direction="outbound", chat=self.chat, purpose="blocking_input", body="secret",
                telegram_message_id=800, now=PAST,
                request={"request_key": new_id(), "input_mode": "secret", "expires_at": LATER})


class NormalizeMediaTests(unittest.TestCase):
    def test_descriptors_and_largest_photo(self):
        for kind, metadata in (("voice", {"duration": 42}), ("audio", {"file_name": "audio.mp3"}),
                               ("document", {"file_name": "file.pdf"})):
            with self.subTest(kind=kind):
                normalized = normalize_update(update(kind, attachment(**metadata)))
                self.assertEqual(normalized["media"][0]["kind"], kind)
                self.assertEqual(normalized["media"][0]["file_id"], "file-1")
        photos = [attachment(file_id="big", width=800, height=700), attachment(file_id="small", width=100, height=100)]
        self.assertEqual(normalize_update(update("photo", photos))["media"][0]["file_id"], "big")

    def test_bad_types_and_unsupported_attachments_keep_the_marker_kind(self):
        for kind, value in (("video", attachment()), ("sticker", attachment()), ("document", {"file_id": "one"})):
            with self.subTest(kind=kind):
                normalized = normalize_update(update(kind, value))
                self.assertEqual(normalized["media"], [])
                self.assertEqual(normalized["attachments"], [kind])
        descriptor = normalize_update(update("voice", attachment(duration=True, mime_type="bad/type; p=x")))["media"][0]
        self.assertNotIn("duration", descriptor)
        self.assertEqual(descriptor["mime_type"], "audio/ogg")

    def test_filename_is_capped_at_a_utf8_boundary_and_audio_types_match(self):
        descriptor = normalize_update(update("document", attachment(file_name="é" * 200)))["media"][0]
        self.assertLessEqual(len(descriptor["file_name"].encode()), 255)
        # The transcription extension is optional. Its bundled code folder is used for this test alone when it is
        # present; an installed package of the same name is used otherwise. Only a genuinely absent extension skips,
        # and a present but broken one fails the test instead of hiding behind the skip.
        from importlib.util import find_spec
        bundled = Path(__file__).resolve().parents[2] / "openrouter" / "code"
        if not bundled.is_dir() and find_spec("qorqut_openrouter") is None:
            self.skipTest("The optional transcription extension is not installed")
        saved_path = list(sys.path)
        saved_modules = {name: module for name, module in sys.modules.items()
                         if name == "qorqut_openrouter" or name.startswith("qorqut_openrouter.")}
        try:
            if bundled.is_dir():
                sys.path.insert(0, str(bundled))
            from qorqut_openrouter.client import AUDIO_TYPES as reference
        finally:
            sys.path[:] = saved_path
            for name in [name for name in sys.modules
                         if (name == "qorqut_openrouter" or name.startswith("qorqut_openrouter."))
                         and name not in saved_modules]:
                del sys.modules[name]
            sys.modules.update(saved_modules)
        self.assertEqual(AUDIO_TYPES, reference)


class FakeSocket:
    def __init__(self, response):
        self.response = bytearray(response)
        self.sent = bytearray()
        self.received = 0

    def settimeout(self, value):
        pass

    def send(self, data):
        self.sent.extend(data)
        return len(data)

    def recv_into(self, buffer):
        count = min(len(buffer), len(self.response))
        buffer[:count] = self.response[:count]
        del self.response[:count]
        self.received += count
        return count

    def close(self):
        pass


class HttpFileTests(unittest.TestCase):
    def setUp(self):
        self.token = "123:synthetic"
        self.api = HttpBotApi(Secret(self.token))

    def test_get_file_and_too_large_provider_response_are_fixed(self):
        with patch.object(self.api, "call", return_value={"file_path": "a/b", "file_size": 9}) as call:
            self.assertEqual(self.api.get_file("id"), {"file_path": "a/b", "file_size": 9})
            call.assert_called_once_with("getFile", {"file_id": "id"})
        error = TelegramApiError("refused", "Bad Request: file is too big " + self.token)
        with patch.object(self.api, "call", side_effect=error), self.assertRaises(TelegramApiError) as caught:
            self.api.get_file("id")
        self.assertEqual(caught.exception.local_code, "too_large")
        self.assertNotIn(self.token, str(caught.exception))
        self.assertNotIn(self.token, repr(caught.exception))

    def test_download_path_and_read_cap(self):
        header = b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n"
        sock = FakeSocket(header + b"a" * 20)
        with patch.object(self.api, "_open", return_value=sock), self.assertRaises(TelegramApiError) as caught:
            self.api.download_file("files/name.jpg", 3)
        self.assertEqual(caught.exception.local_code, "too_large")
        self.assertIn(b"GET /file/bot123:synthetic/files/name.jpg HTTP/1.1", sock.sent)
        self.assertLessEqual(sock.received, len(header) + 4)
        self.assertNotIn(self.token, str(caught.exception))

    def test_download_success_and_non_200_are_fixed(self):
        sock = FakeSocket(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ndata")
        with patch.object(self.api, "_open", return_value=sock):
            self.assertEqual(self.api.download_file("files/name.jpg", 4), b"data")
        sock = FakeSocket(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        with patch.object(self.api, "_open", return_value=sock), self.assertRaises(TelegramApiError) as caught:
            self.api.download_file("files/name.jpg", 4)
        self.assertNotIn(self.token, str(caught.exception))

    def test_bad_paths_never_connect_or_expose_the_token(self):
        for path in ("", "/a", "../a", "a/../b", "a\\b", "https://host/a", "a?b", "a#b", "a\nb", "x" * 513):
            with self.subTest(path=path), patch.object(self.api, "_open") as opened:
                with self.assertRaises(TelegramApiError) as caught:
                    self.api.download_file(path, 10)
                opened.assert_not_called()
                self.assertNotIn(self.token, str(caught.exception))
                self.assertNotIn(self.token, repr(caught.exception))


class InboundMediaTests(MediaFixture):
    def test_voice_is_transcribed_without_keeping_audio(self):
        self.run_updates(update("voice", attachment(duration=42, mime_type="audio/ogg")))
        body, = [row["body"] for row in self.messages()]
        self.assertIn("[Voice note 0:42, transcribed automatically. It may contain mistakes.]\nheard words", body)
        self.assertEqual([path.name for path in self.folder.iterdir()], ["11.voice.transcript.txt"])
        self.assertEqual((self.folder / "11.voice.transcript.txt").read_text(), "heard words")
        self.assertEqual(self.notices(), [])

    def test_photo_and_caption_are_delivered_in_order_and_privately(self):
        photo = attachment(width=300, height=400)
        self.run_updates(update("photo", [photo], text="A caption"))
        body = self.messages()[0]["body"]
        path = self.folder / "11.jpg"
        self.assertIn(f"A caption\n[Photo saved: {path}. Open it with Read.]", body)
        self.assertEqual(path.read_bytes(), self.api.data)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.notices(), [])

    def test_document_name_stays_in_its_download_folder(self):
        doc = attachment(file_name="../../evil name?.pdf", mime_type="application/pdf")
        self.run_updates(update("document", doc))
        files = list(self.folder.iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].parent, self.folder)
        self.assertEqual(files[0].name, "11-_.._evil name_.pdf")
        self.assertEqual(files[0].read_bytes(), self.api.data)
        self.assertEqual(list((self.root / "instance").rglob("*.pdf")), files)

    def test_audio_document_is_saved_and_transcribed(self):
        doc = attachment(file_name="sound.mp3", mime_type="audio/mpeg")
        self.run_updates(update("document", doc))
        self.assertEqual((self.folder / "11-sound.mp3").read_bytes(), self.api.data)
        self.assertEqual((self.folder / "11-sound.mp3.transcript.txt").read_text(), "heard words")
        self.assertEqual(self.router.calls, [(self.api.data, "audio/mpeg")])
        self.assertIn("Audio file saved:", self.messages()[0]["body"])
        self.assertIn("heard words", self.messages()[0]["body"])

    def test_a_ready_contract_openrouter_transcribes_and_is_read_on_a_real_connection(self):
        registry = with_router(self.bridge, self.router)
        self.run_updates(update("voice", attachment(duration=2, mime_type="audio/ogg; codecs=opus")))
        self.assertIn("heard words", self.messages()[-1]["body"])
        self.assertEqual(self.router.calls[-1][1], "audio/ogg")
        self.assertEqual(len(registry.connections), 1)
        self.assertIsNotNone(registry.connections[0])

    def test_a_failing_transcription_logs_only_the_error_type(self):
        with_router(self.bridge, FakeRouter(error=RuntimeError("secret words")))
        with self.assertLogs("qorqut_telegram.inbound_media", "WARNING") as logged:
            self.run_updates(update("voice", attachment(duration=2)))
        self.assertTrue(any("RuntimeError" in line for line in logged.output))
        self.assertFalse(any("secret words" in line for line in logged.output))

    def test_transcription_failures_are_delivered_with_one_notice(self):
        cases = [
            (None, "[Voice note 0:02 not transcribed: OpenRouter is not connected (Settings, Connections).]", "not_connected"),
            (("not_ready", FakeRouter()),
             "[Voice note 0:02 not transcribed: OpenRouter is not connected (Settings, Connections).]", "not_connected"),
            (FakeRouter(error=DomainError("validation_error", "no")),
             "[Voice note 0:02 not transcribed: this kind of audio is not supported.]", "unsupported"),
            (FakeRouter(error=RuntimeError("no")),
             "[Voice note 0:02 not transcribed: OpenRouter did not return text.]", "failed"),
        ]
        for number, (router, text, code) in enumerate(cases, 1):
            with self.subTest(code=code, number=number):
                if isinstance(router, tuple):
                    with_router(self.bridge, router[1], status="needs_setup")
                else:
                    with_router(self.bridge, router)
                self.run_updates(update("voice", attachment(duration=2), update_id=number))
                self.assertIn(text, self.messages()[-1]["body"])
                self.assertEqual(len(self.notices()), number)
                self.assertIn("audio that was not transcribed", self.notices()[-1]["body"])
                row = self.read("SELECT normalized_json FROM telegram_updates WHERE update_id=?", number)[0]
                self.assertEqual(json.loads(row["normalized_json"])["media"][0]["note"], code)

    def test_oversized_descriptor_provider_and_download_are_not_saved(self):
        too_big = attachment(file_size=TELEGRAM_DOWNLOAD_LIMIT + 1, file_name="huge.pdf")
        self.run_updates(update("document", too_big))
        self.assertEqual(self.api.calls, [])
        self.assertIn("a file over 20 MB", self.notices()[-1]["body"])
        self.api.get_error = TelegramApiError("refused", "too large", local_code="too_large")
        self.run_updates(update("document", attachment(), update_id=2))
        self.assertIn("a file over 20 MB", self.notices()[-1]["body"])
        self.api.get_error = None
        self.api.download_error = TelegramApiError("refused", "too large", local_code="too_large")
        self.run_updates(update("document", attachment(), update_id=3))
        self.assertIn("a file over 20 MB", self.notices()[-1]["body"])
        self.api.download_error = None
        self.api.data = b"x" * (TELEGRAM_DOWNLOAD_LIMIT + 1)
        with patch.object(self.api, "get_file", return_value={"file_path": "files/big", "file_size": None}):
            self.run_updates(update("document", attachment(), update_id=4))
        self.assertIn("a file over 20 MB", self.notices()[-1]["body"])
        self.assertFalse(self.folder.exists())
        self.assertEqual(list(self.root.rglob(".incoming-*")), [])

    def test_download_failure_delivers_message_without_partial_file(self):
        self.api.download_error = TelegramApiError("unreachable", "unavailable")
        self.run_updates(update("document", attachment(file_name="a.pdf")))
        self.assertIn("[File not downloaded (a.pdf): Telegram did not send the file.]", self.messages()[0]["body"])
        self.assertIn("a file Telegram did not send", self.notices()[0]["body"])
        self.assertFalse(self.folder.exists())
        self.assertEqual(list(self.root.rglob(".incoming-*")), [])

    def test_save_failure_delivers_a_notice_without_partial_files(self):
        from qorqut_telegram.inbound_media import Downloads
        with patch.object(Downloads, "write", side_effect=OSError("test")):
            self.run_updates(update("document", attachment(file_name="a.pdf")))
        self.assertIn("[File not saved (a.pdf): the file could not be written to your downloads.]", self.messages()[0]["body"])
        self.assertIn("a file that could not be saved", self.notices()[0]["body"])
        self.assertEqual(list(self.root.rglob(".incoming-*")), [])

    def test_media_lines_state_each_outcome_once(self):
        """The exact media lines: the outcome is named once and then the reason, never both prefixed."""
        self.api.data = b"x" * 2048
        too_big = attachment(file_size=TELEGRAM_DOWNLOAD_LIMIT + 1, file_name="huge.pdf")
        self.run_updates(update("document", too_big, update_id=1))
        self.assert_media_line("[File not downloaded (huge.pdf): Telegram lets bots download files of at most 20 MB.]")
        self.api.download_error = TelegramApiError("unreachable", "unavailable")
        self.run_updates(update("photo", [attachment(width=1, height=1)], update_id=2))
        self.assert_media_line("[Photo not downloaded: Telegram did not send the file.]")
        self.api.download_error = None
        with patch.object(Downloads, "write", side_effect=OSError("test")):
            self.run_updates(update("document", attachment(file_name="a.pdf"), update_id=3))
        self.assert_media_line("[File not saved (a.pdf): the file could not be written to your downloads.]")
        with_router(self.bridge, None)
        self.run_updates(update("voice", attachment(duration=42, mime_type="audio/ogg"), update_id=4))
        self.assert_media_line("[Voice note 0:42 not transcribed: OpenRouter is not connected (Settings, Connections).]")
        with_router(self.bridge, FakeRouter(error=DomainError("validation_error", "no")))
        self.run_updates(update("voice", attachment(mime_type="audio/ogg"), update_id=5))
        self.assert_media_line("[Voice note not transcribed: this kind of audio is not supported.]")
        with_router(self.bridge, FakeRouter(error=RuntimeError("no")))
        self.run_updates(update("audio", attachment(file_name="note.mp3", mime_type="audio/mpeg"), update_id=6))
        self.assert_media_line(f"[Audio file saved: {self.folder / '16-note.mp3'} (audio/mpeg, 2.0 KB). "
                               "Not transcribed: OpenRouter did not return text.]")
        for row in self.messages():
            for line in row["body"].splitlines():
                self.assertNotIn("Not downloaded: Not", line)
                self.assertNotIn("transcribed: Not", line)

    def assert_media_line(self, expected):
        """The delivered body is the message header and then that media line alone."""
        self.assertEqual(self.messages()[-1]["body"].split("\n", 1)[1], expected)

    def test_one_failed_descriptor_does_not_stop_another(self):
        def get_file(file_id):
            if file_id == "bad":
                raise TelegramApiError("unreachable", "unavailable")
            return {"file_path": "files/good", "file_size": len(self.api.data)}

        raw = update("document", attachment(file_id="bad"), voice=attachment(file_id="good", duration=2))
        with patch.object(self.api, "get_file", side_effect=get_file):
            self.run_updates(raw)
        self.assertIn("[File not downloaded: Telegram did not send the file.]", self.messages()[0]["body"])
        self.assertIn("heard words", self.messages()[0]["body"])
        self.assertEqual(len(self.notices()), 1)

    def test_unrouted_messages_do_not_fetch(self):
        samples = [
            update("voice", attachment(), update_id=1, actor_id=999),
            update("voice", attachment(), update_id=2, **{"from": {"id": 123, "is_bot": True}}),
            update("voice", attachment(), update_id=3, chat_id=999),
            update("voice", attachment(), update_id=4, chat_id=102),
            update("voice", attachment(), update_id=5, sent_at="2026-11-01T07:00:00.000000Z"),
        ]
        self.run_updates(*samples)
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.messages(), [])
        prepared = self.bridge.inbound.prepare([normalize_update(update("voice", attachment(), update_id=6))])
        self.binding["generation"] = 2
        self.bridge.inbound_media.fetch(prepared)
        self.assertEqual(self.api.calls, [])

    def test_secret_guard_covers_pending_and_replies(self):
        self.request()
        self.run_updates(update("voice", attachment(), update_id=1),
                         update("document", attachment(file_name="secret.txt"), update_id=2,
                                text="a caption", reply_to_message={"message_id": 800}))
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.router.calls, [])
        self.assertEqual(self.messages(), [])
        self.assertEqual(len(self.notices()), 2)
        self.assertTrue(all("Please type it." in notice["body"] for notice in self.notices()))
        for row in self.read("SELECT normalized_json, reason FROM telegram_updates ORDER BY update_id"):
            data = json.loads(row["normalized_json"])
            self.assertEqual(row["reason"], "refused_secret_needs_text")
            self.assertNotIn("media", data)
            self.assertNotIn("text", data)

    def test_reply_to_a_closed_secret_prompt_is_still_refused(self):
        request = self.request()
        with self.database.transaction() as uow:
            store.close_request(uow, request, "cancelled", PAST)
        self.run_updates(update("voice", attachment(), reply_to_message={"message_id": 800}))
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.router.calls, [])
        self.assertEqual(self.messages(), [])
        self.assertEqual(len(self.notices()), 1)
        self.assertIn("Please type it.", self.notices()[0]["body"])

    def test_ignored_update_loses_media_in_normalized_json(self):
        self.run_updates(update("voice", attachment(), actor_id=999))
        row, = self.read("SELECT normalized_json, state FROM telegram_updates")
        self.assertEqual(row["state"], "ignored")
        data = json.loads(row["normalized_json"])
        for key in ("media", "text", "attachments"):
            self.assertNotIn(key, data)

    def test_long_transcript_is_cut_and_file_keeps_the_full_text(self):
        self.router.text = "x" * 20000
        self.run_updates(update("voice", attachment(duration=42)))
        body = self.messages()[0]["body"]
        path = self.folder / "11.voice.transcript.txt"
        self.assertLessEqual(len(body), 16000)
        self.assertTrue(body.endswith(f"[Transcript cut here. The full text is in {path}.]"))
        self.assertEqual(path.read_text(), self.router.text)
        telegram_body = self.read("SELECT body FROM telegram_messages WHERE direction='inbound'")[0]["body"]
        self.assertTrue(body.endswith(telegram_body))
        self.assertEqual(self.notices(), [])

    def test_transcript_write_failure_small_and_long(self):
        from qorqut_telegram.inbound_media import Downloads
        original = Downloads.write

        def fail_transcript(folder, name, data):
            if name.endswith(".transcript.txt"):
                raise OSError("test")
            return original(folder, name, data)

        with patch.object(Downloads, "write", side_effect=fail_transcript):
            self.run_updates(update("voice", attachment(), update_id=1))
            self.assertIn("heard words", self.messages()[-1]["body"])
            self.assertEqual(self.notices(), [])
            self.router.text = "y" * 20000
            self.run_updates(update("voice", attachment(), update_id=2))
        self.assertTrue(self.messages()[-1]["body"].endswith("[Transcript cut here. The rest could not be saved.]"))
        self.assertIn("a transcript too long to pass on in full", self.notices()[-1]["body"])

    def test_stored_results_replay_without_api_calls(self):
        items = self.bridge.inbound.prepare([normalize_update(update("voice", attachment()))])
        self.bridge.inbound_media.fetch(items)
        with self.database.transaction() as uow:
            store.store_batch(uow, self.config.bot_id, items, now=NOW, polled_at=NOW)
        self.api.calls.clear()
        self.router.calls.clear()
        self.bridge.inbound.process_pending()
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.router.calls, [])
        self.assertIn("heard words", self.messages()[0]["body"])

    def test_voice_then_text_preserves_order(self):
        self.run_updates(update("voice", attachment(), update_id=1), update(update_id=2, text="after"))
        bodies = [row["body"] for row in self.messages()]
        self.assertIn("heard words", bodies[0])
        self.assertTrue(bodies[1].endswith("after"))

    def test_provider_calls_run_outside_storage_units(self):
        from qorqut_operations.storage.database import unit_memo
        get_file = self.api.get_file
        download = self.api.download_file
        transcribe = self.router.transcribe

        def outside(method):
            def check(*args):
                self.assertIsNone(unit_memo())
                return method(*args)
            return check

        with patch.object(self.api, "get_file", side_effect=outside(get_file)), \
             patch.object(self.api, "download_file", side_effect=outside(download)), \
             patch.object(self.router, "transcribe", side_effect=outside(transcribe)):
            self.run_updates(update("voice", attachment()))
        self.assertIn("heard words", self.messages()[0]["body"])

    def test_unsupported_marker_and_combined_notice(self):
        self.run_updates(update("video", attachment(), text="hello"))
        self.assertIn("[Telegram attachment not delivered: video]", self.messages()[-1]["body"])
        self.assertIn("Only photos, files, voice notes and audio", self.notices()[-1]["body"])
        self.api.get_error = TelegramApiError("refused", "too large", local_code="too_large")
        self.run_updates(update("voice", attachment(), update_id=2, video=attachment()))
        self.assertEqual(len(self.notices()), 2)
        self.assertIn("a file over 20 MB", self.notices()[-1]["body"])
        self.assertIn("attachments that are not passed on", self.notices()[-1]["body"])

    def test_post_storage_refusal_has_one_notice_and_replays_without_download(self):
        items = self.bridge.inbound.prepare([normalize_update(update("voice", attachment()))])
        self.bridge.inbound_media.fetch(items)
        with self.database.transaction() as uow:
            store.store_batch(uow, self.config.bot_id, items, now=NOW, polled_at=NOW)
        self.api.calls.clear()
        with patch.object(self.bridge, "check_agent_chat", side_effect=DomainError("binding_invalid", "offline")):
            self.bridge.inbound.process_pending()
        self.assertEqual(self.messages(), [])
        self.assertEqual(len(self.notices()), 1)
        self.assertIn("agent is not active", self.notices()[0]["body"])
        self.assertEqual(self.api.calls, [])
        self.bridge.inbound.process_pending()
        self.assertEqual(self.api.calls, [])

    def test_long_caption_and_synthetic_fixed_lines_fit(self):
        self.run_updates(update("photo", [attachment(width=1, height=1)], text="c" * 16000))
        body = self.messages()[0]["body"]
        self.assertLessEqual(len(body), 16000)
        self.assertIn("[Caption cut here.]\n[Photo saved:", body)
        from qorqut_telegram.inbound import media_text
        descriptors = [{"kind": "photo", "saved_path": "x" * 200}]
        synthetic = media_text(None, descriptors, [], 80)
        self.assertLessEqual(len(synthetic), 80)
        self.assertTrue(synthetic.endswith("[Message cut here.]"))


class BlockingRouter:
    """A transcription that holds until the test releases it."""

    def __init__(self, hold=5):
        self.entered, self.release, self.hold = threading.Event(), threading.Event(), hold

    def status(self):
        return "connected"

    def transcribe(self, data, mime):
        self.entered.set()
        self.release.wait(self.hold)
        return {"text": "too late"}


class StopDuringMediaTests(MediaFixture):
    def state(self):
        with self.database.read() as uow:
            return store.get_state(uow)

    def test_a_refused_token_is_told_once_and_again_when_it_works(self):
        told = []
        self.bridge.token_changed = lambda: told.append(self.bridge.token_refused)
        works, answers = self.api.get_updates, [401, 401, None, 502, None]

        def get_updates(offset, timeout):
            code = answers.pop(0)
            if code is not None:
                raise TelegramApiError("refused" if code == 401 else "uncertain", "no", error_code=code)
            return works(offset, timeout)

        with patch.object(self.api, "get_updates", get_updates):
            while answers:
                poll_once(self.bridge)
        self.assertEqual(told, [True, False])

    def test_a_stop_during_a_transcription_returns_within_the_allowance_and_stores_nothing(self):
        router = BlockingRouter()
        with_router(self.bridge, router)
        self.api.updates = [update("voice", attachment(duration=2))]
        results = []
        poller = threading.Thread(target=lambda: results.append(poll_once(self.bridge)), daemon=True)
        self.bridge._threads = {"poller": poller}
        poller.start()
        self.assertTrue(router.entered.wait(5))
        started = time.monotonic()
        self.bridge.stop()
        elapsed = time.monotonic() - started
        router.release.set()
        poller.join(5)
        self.assertLess(elapsed, DEFAULT_STOP_TIMEOUT)
        self.assertFalse(poller.is_alive())
        self.assertEqual(results, [1.0])
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.read("SELECT * FROM telegram_updates"), [])
        self.assertEqual(self.state()["poll_offset"], 0)
        self.assertFalse((self.folder / "11.voice.transcript.txt").exists())

    def test_a_stop_before_a_download_fetches_and_stores_nothing(self):
        self.bridge._stop.set()
        self.api.updates = [update("document", attachment(file_name="a.pdf"))]
        self.assertEqual(poll_once(self.bridge), 1.0)
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.read("SELECT * FROM telegram_updates"), [])
        self.assertEqual(self.state()["poll_offset"], 0)
        self.assertFalse(self.folder.exists())
