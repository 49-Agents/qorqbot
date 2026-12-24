"""The OpenRouter extension under the extension contract: what its folder declares, how the owner's key is kept and
checked (pasted, or brought by a sign-in), who may read its status, and what voice input sends and where it reads its
settings. Nothing is contacted: the client is a stand-in."""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from qorqut_operations.contracts import DomainError
from qorqut import extension_registry
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import KEY_REFUSED, SIGN_IN_EXPIRED, SIGN_IN_SECONDS, KeySetup
from qorqut.extensions import ExtensionSet
from qorqut_system import private_files

# The extension is bundled source beside the host: one built-in folder under the extension contract, its code in ``code/``.
FOLDER = Path(__file__).resolve().parents[2] / "extensions" / "openrouter"
sys.path.insert(0, str(FOLDER / "code"))

from qorqut_openrouter import config as settings, operations
from qorqut_openrouter.client import Answer, OpenRouterClient, multipart
from qorqut_openrouter.extension import FIELDS, OpenRouter, can_return_to, challenge, create

# Made-up values in the shape of a key. They are assembled from words so a secret scanner does not read them as real ones.
KEY = "-".join(("made", "up", "openrouter", "key", "for", "tests"))
OTHER_KEY = "-".join(("another", "made", "up", "key", "for", "tests"))
CODE = "-".join(("made", "up", "sign", "in", "code"))
LOCAL = "http://127.0.0.1:8090/"
MODEL = "openai/gpt-4o-mini-transcribe"


class FakeClient:
    def __init__(self):
        self.exchanges, self.checked, self.recordings = [], [], []
        self.refuse_key = self.refuse_code = False
        self.issued = KEY

    def exchange(self, code, verifier):
        self.exchanges.append((code, verifier))
        if self.refuse_code:
            raise DomainError("openrouter_key_refused", "OpenRouter did not accept the sign-in")
        return self.issued

    def key_info(self, key):
        self.checked.append(key)
        if self.refuse_key:
            raise DomainError("openrouter_key_refused", "OpenRouter did not accept this key")
        return {"limit_usd": 10, "remaining_usd": 7.5, "used_usd": 2.5, "free_tier": False}

    def transcribe(self, key, audio, *, media_type, model, language=None, provider=None):
        self.recordings.append(NS(key=key, audio=audio, media_type=media_type, model=model, language=language,
                                  provider=provider))
        return {"text": "hello there", "cost_usd": 0.0004, "seconds": 3.2}


class Registry:
    def __init__(self):
        self.descriptors = {}

    def register(self, descriptor):
        self.descriptors[descriptor.name] = descriptor


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "instance"
        private_files.make_private_directory(self.root / "config", parents=True)
        private_files.make_private_directory(self.root)
        self.client, self.now = FakeClient(), [1000.0]
        self.extension = create(client=self.client, clock=lambda: self.now[0])
        self.registry = Registry()
        self.profile = NS(data={"role": {"id": "ordubashy"}, "status": "active"}, scope=NS(kind="ecosystem"))
        resolver = NS(profile=lambda principal, connection=None: (self.profile, None))
        self.runtime = NS(paths=NS(instance_root=self.root), registry=self.registry, resolver=resolver, database=None,
                          extension_private=lambda ext_id: PrivateFolder(self.root, ext_id))
        self.extension.install(self.runtime)
        self.handler = self.extension.setup_handler()
        self.folder = self.extension.folder
        self.agent = NS(principal_kind="agent", principal_id="agent-1", principal=object(), project_id=None)

    def save_key(self, key=KEY):
        """The set-up's saved value, as ``KeySetup.accept`` writes it."""
        self.folder.write("setup.json", json.dumps({"key": key}, sort_keys=True).encode())

    def status(self, *, coordinator="agent-1", context=None):
        with mock.patch("qorqut.management.ManagementService._coordinator", return_value=coordinator):
            return self.registry.descriptors[operations.STATUS].read(context or self.agent, {}, None, NS(connection=None))

    def refused(self, code, call, *args, **kwargs):
        with self.assertRaises(DomainError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def files(self, value):
        return sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*")
                      if path.is_file() and value.encode() in path.read_bytes())


class DeclarationTest(Base):
    def test_the_extension_gives_only_the_contract_parts_its_one_read_and_its_one_owner_route(self):
        ExtensionSet((create(),))
        self.assertEqual(extension_registry._unused_parts(create()), [])
        descriptor = self.registry.descriptors[operations.STATUS]
        self.assertEqual((descriptor.effect_kind, descriptor.default_mode, descriptor.supports_signoff), ("read", "allow", False))
        self.assertEqual(set(descriptor.scope_kinds), {"global"})
        self.assertEqual([entry.name for item in self.extension.catalog() for entry in item.entries], ["openrouter_status"])
        # The old key and connect routes are gone: the card's key form and sign-in replace them.
        self.assertEqual([(route.method, route.path) for route in self.extension.owner_routes()],
                         [("POST", ("root", "extensions", "openrouter", "transcribe"))])
        self.assertFalse(hasattr(self.extension, "change_key"))
        self.assertIsInstance(self.handler, KeySetup)
        self.assertEqual(self.handler.fields, ("key",))
        self.assertEqual([(field.id, field.secret) for field in FIELDS], [("key", True)])

    def test_the_factory_takes_no_configuration(self):
        self.assertEqual(create().id, "openrouter")
        create({})                                  # an empty entry changes nothing
        for wrong in ({"transcription_model": MODEL}, {"transcription_provider": "groq"}, {"key": KEY}):
            refused = self.refused("invalid_installation", create, wrong)
            self.assertIn("settings.json", refused.message)

    def test_the_status_tool_keeps_its_name_and_the_extension_its_old_selection_name(self):
        self.assertEqual(operations.NAMES, ("openrouter_status",))
        from qorqut_openrouter import extension
        self.assertEqual(extension.ID, "openrouter")
        # The status tool is no longer bound by a policy rule: the manifest's agents.allowed and the handler decide.
        self.assertEqual(create().policy_rules(), {})
        self.assertEqual(create().error_statuses(), {})


class DormancyTest(Base):
    def test_the_factory_and_install_read_no_key_and_no_settings_file_and_contact_nothing(self):
        # Damaged files in the private folder: a factory or an install that read one would refuse here.
        self.folder.write("setup.json", b"not a set-up")
        self.folder.write("settings.json", b"not settings")
        extension = create(client=self.client)
        extension.install(self.runtime)
        self.assertEqual((self.client.checked, self.client.exchanges, self.client.recordings), ([], [], []))
        # The settings are read at a call: the damaged file refuses the call with one fixed sentence.
        self.refused("invalid_configuration", settings.read, self.folder)

    def test_an_install_creates_no_private_folder(self):
        self.assertFalse(self.folder.path.exists())
        self.assertEqual(self.handler.status().state, "not_set_up")
        self.assertFalse(self.folder.path.exists())


class StatusTest(Base):
    def test_before_a_key_ordubashy_learns_how_the_owner_connects_and_nothing_is_contacted(self):
        answer = self.status()
        self.assertEqual(answer["status"], "not_set_up")
        self.assertIn("Settings, Connections", answer["how_to_connect"])
        self.assertIn("Never ask for the key in Chat", answer["how_to_connect"])
        self.assertNotIn("presses Connect", answer["how_to_connect"])   # the card has Sign in and Paste a key now
        self.assertIn("Sign in", answer["how_to_connect"])
        self.assertEqual(self.client.checked, [])

    def test_once_connected_it_reports_the_keys_limit_and_never_the_key(self):
        self.save_key(f"  {KEY}\n")                    # the set-up keeps what the owner typed
        answer = self.status()
        self.assertEqual((answer["status"], answer["key"]["remaining_usd"]), ("connected", 7.5))
        self.assertNotIn(KEY, repr(answer))
        self.assertEqual(self.client.checked, [KEY])

    def test_a_key_openrouter_no_longer_accepts_is_reported_as_refused(self):
        self.save_key()
        self.client.refuse_key = True
        self.assertEqual(self.status()["status"], "key_refused")

    def test_only_the_configured_ordubashy_in_the_global_scope_may_read_it(self):
        self.refused("forbidden", self.status, coordinator="another-agent")
        self.refused("forbidden", self.status, context=NS(principal_kind="human", principal_id="owner", principal=object(),
                                                         project_id=None))
        self.refused("forbidden", self.status, context=NS(principal_kind="agent", principal_id="agent-1", principal=object(),
                                                         project_id="b1"))
        self.profile.data["role"]["id"] = "global-worker"
        self.refused("forbidden", self.status)
        self.profile.data.update(role={"id": "ordubashy"}, status="archived")
        self.refused("forbidden", self.status)


class SignInTest(Base):
    def start(self, return_url=LOCAL):
        return self.handler.sign_in_start(return_url)

    def test_signing_in_sends_only_a_challenge_and_returns_to_the_dashboard_that_asked(self):
        started = self.start()
        self.assertEqual((started.state, started.note), ("not_set_up", ""))
        url = urlsplit(started.open_url)
        query = parse_qs(url.query)
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "openrouter.ai", "/auth"))
        self.assertEqual(query["callback_url"], [LOCAL])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["key_label"], ["Qorqbot"])
        finished = self.handler.sign_in_finish(CODE, LOCAL)
        self.assertEqual((finished.state, finished.note), ("ready", ""))
        (code, verifier), = self.client.exchanges
        self.assertEqual((code, query["code_challenge"]), (CODE, [challenge(verifier)]))
        self.assertNotIn(verifier, url.query)
        self.assertEqual((self.extension.key(), self.client.checked), (KEY, [KEY]))
        self.assertEqual(json.loads((self.folder.path / "setup.json").read_bytes()), {"key": KEY})
        path = self.folder.path / "setup.json"
        if os.name == "nt":
            # Windows keeps no modes: 0600 is the protected access list that names this user alone.
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(path)))
        else:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_code_is_used_once_and_only_by_the_sign_in_that_asked_for_it(self):
        self.refused(KEY_REFUSED, self.handler.sign_in_finish, CODE, LOCAL)
        self.start()
        self.refused(KEY_REFUSED, self.handler.sign_in_finish, CODE, "https://elsewhere.example/")
        self.start()
        self.handler.sign_in_finish(CODE, LOCAL)
        problem = self.refused(KEY_REFUSED, self.handler.sign_in_finish, CODE, LOCAL)
        self.assertEqual(problem.message, SIGN_IN_EXPIRED)
        self.assertEqual(len(self.client.exchanges), 1)

    def test_a_sign_in_left_too_long_or_refused_by_openrouter_saves_nothing(self):
        self.start()
        self.now[0] += SIGN_IN_SECONDS + 1
        self.refused(KEY_REFUSED, self.handler.sign_in_finish, CODE, LOCAL)
        self.start()
        self.client.refuse_code = True
        self.refused("openrouter_key_refused", self.handler.sign_in_finish, CODE, LOCAL)
        self.start()
        self.client.refuse_code, self.client.refuse_key = False, True
        refused = self.handler.sign_in_finish(CODE, LOCAL)
        self.assertEqual((refused.state, refused.note), ("needs_attention", "OpenRouter did not accept this key"))
        self.assertEqual(self.handler.values(), None)
        self.assertEqual(self.files(KEY), [])

    def test_signing_in_needs_a_dashboard_openrouter_can_return_to(self):
        for origin, allowed in (("http://localhost:8090", True), ("http://127.0.0.1", True), ("http://[::1]:8090", True),
                                ("https://qorqbot.example", True), ("http://192.168.1.20:8090", False),
                                ("http://qorqbot.example", False)):
            self.assertEqual(can_return_to(origin), allowed, origin)
        for address in ("http://192.168.1.20:8090/", "http://qorqbot.example/"):
            problem = self.refused("operation_unavailable", self.start, address)
            self.assertIn("Paste an OpenRouter key", problem.message)
        self.assertEqual(self.client.exchanges, [])

    def test_a_key_pasted_meanwhile_ends_the_open_sign_in(self):
        self.start()
        self.assertEqual(self.handler.accept({"key": OTHER_KEY}).state, "ready")
        self.refused(KEY_REFUSED, self.handler.sign_in_finish, CODE, LOCAL)
        self.assertEqual(self.extension.key(), OTHER_KEY)
        self.assertEqual(self.client.exchanges, [])


class KeyTest(Base):
    def test_a_pasted_key_is_checked_with_openrouter_then_kept_private_and_never_returned(self):
        self.assertEqual(self.handler.status().state, "not_set_up")
        self.assertIsNone(self.extension.key())
        self.assertEqual(self.handler.accept({"key": f"  {KEY}\n"}).state, "ready")
        self.assertEqual(self.client.checked, [KEY])
        path = self.folder.path / "setup.json"
        self.assertEqual(json.loads(path.read_bytes()), {"key": f"  {KEY}\n"})        # what the owner typed
        self.assertEqual(self.extension.key(), KEY)                                   # stripped for the call
        self.assertEqual(self.files(KEY), ["private/extensions/openrouter/setup.json"])
        if os.name == "nt":
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(path)))
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(self.folder.path)))
        else:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(self.folder.path).st_mode & 0o777, 0o700)
        self.handler.accept({"key": OTHER_KEY})          # replaced, not appended
        self.assertEqual(self.extension.key(), OTHER_KEY)
        self.assertEqual(self.handler.disconnect().state, "not_set_up")
        self.assertFalse(path.exists())
        self.assertEqual(self.files(OTHER_KEY), [])

    def test_a_key_openrouter_refuses_or_a_malformed_one_is_not_saved_and_names_no_part_of_it(self):
        self.client.refuse_key = True
        refused = self.handler.accept({"key": KEY})
        self.assertEqual((refused.state, refused.note), ("needs_attention", "OpenRouter did not accept this key"))
        self.assertNotIn(KEY, refused.note)
        self.client.refuse_key = False
        self.client.checked.clear()
        for wrong in ("short", "has a space in the middle of it"):
            refused = self.handler.accept({"key": wrong})
            self.assertEqual(refused.state, "needs_attention")
            self.assertIn("does not look like an OpenRouter key", refused.note)
            self.assertNotIn(wrong, refused.note)
        self.assertEqual(self.client.checked, [])        # a malformed value never reaches OpenRouter
        self.assertEqual(self.handler.status().state, "not_set_up")
        self.assertEqual(self.files(KEY), [])

    def test_an_openrouter_that_cannot_be_reached_keeps_its_own_sentence(self):
        def unreachable(key):
            raise DomainError("operation_unavailable", "OpenRouter could not be reached. Try again in a moment.")
        self.client.key_info = unreachable
        refused = self.handler.accept({"key": KEY})
        self.assertEqual((refused.state, refused.note),
                         ("needs_attention", "OpenRouter could not be reached. Try again in a moment."))

    def test_a_saved_key_that_is_not_the_shape_of_a_key_is_refused_for_a_call(self):
        self.save_key("short")
        self.refused("operation_unavailable", self.extension.key)

    @unittest.skipIf(sys.platform == "win32",
                     "Windows has no chmod: a file's access rules are not widened by its mode; the layer's own Windows "
                     "tests hold a file others may read")
    def test_a_set_up_file_others_can_read_is_refused(self):
        self.save_key()
        os.chmod(self.folder.path / "setup.json", 0o644)
        with self.assertRaises(DomainError):
            self.extension.key()


class SettingsTest(Base):
    def test_without_a_file_the_defaults_stand(self):
        saved = settings.read(self.folder)
        self.assertEqual((saved.transcription_model, saved.transcription_provider), ("openai/whisper-large-v3-turbo", "groq"))
        self.assertFalse(self.folder.path.exists())

    def test_a_model_and_a_provider_are_read_from_settings_json_beside_the_set_up(self):
        self.folder.write("settings.json", json.dumps({"transcription_model": MODEL, "transcription_provider": "openai"}).encode())
        saved = settings.read(self.folder)
        self.assertEqual((saved.transcription_model, saved.transcription_provider), (MODEL, "openai"))
        self.folder.write("settings.json", json.dumps({"transcription_model": MODEL}).encode())
        self.assertEqual(settings.read(self.folder).transcription_provider, "groq")
        self.folder.write("settings.json", json.dumps({"transcription_provider": ""}).encode())
        saved = settings.read(self.folder)
        self.assertEqual((saved.transcription_model, saved.transcription_provider), ("openai/whisper-large-v3-turbo", ""))

    def test_a_file_that_cannot_be_read_names_another_setting_or_holds_a_wrong_value_is_refused_with_one_sentence(self):
        for text in (b"not json", b"[]", b'{"key": "x"}', b'{"transcription_model": "whisper"}', b'{"transcription_model": 3}',
                     b'{"transcription_provider": "Deep Infra"}', b'{"transcription_provider": null}'):
            with self.subTest(text=text):
                self.folder.write("settings.json", text)
                refused = self.refused("invalid_configuration", settings.read, self.folder)
                self.assertEqual(refused.message, settings.INVALID)


class VoiceInputTest(Base):
    def test_a_recording_goes_to_openrouter_with_the_owners_key_and_the_default_model(self):
        self.save_key(f"  {KEY}\n")
        answer = self.extension.transcribe(b"audio-bytes", "audio/webm", "en")
        self.assertEqual(answer, {"text": "hello there", "cost_usd": 0.0004})
        sent, = self.client.recordings
        self.assertEqual((sent.key, sent.audio, sent.media_type, sent.model, sent.language, sent.provider),
                         (KEY, b"audio-bytes", "audio/webm", "openai/whisper-large-v3-turbo", "en", "groq"))

    def test_the_model_and_provider_an_installation_had_set_are_used(self):
        self.save_key()
        self.folder.write("settings.json", json.dumps({"transcription_model": MODEL, "transcription_provider": ""}).encode())
        self.extension.transcribe(b"audio-bytes", "audio/webm")
        sent, = self.client.recordings
        self.assertEqual((sent.model, sent.provider), (MODEL, ""))

    def test_a_damaged_settings_file_refuses_the_call_before_anything_is_sent(self):
        self.save_key()
        self.folder.write("settings.json", b"not settings")
        refused = self.refused("invalid_configuration", self.extension.transcribe, b"audio-bytes", "audio/webm")
        self.assertEqual(refused.message, settings.INVALID)
        self.assertEqual(self.client.recordings, [])

    def test_without_a_key_nothing_is_sent_and_the_owner_is_told_where_to_connect(self):
        problem = self.refused("operation_unavailable", self.extension.transcribe, b"audio-bytes", "audio/webm")
        self.assertIn("Settings, Connections", problem.message)
        self.assertEqual(self.client.recordings, [])

    def test_an_empty_or_unsupported_recording_or_a_wrong_language_is_refused_before_openrouter(self):
        self.save_key()
        self.refused("validation_error", self.extension.transcribe, b"", "audio/webm")
        self.refused("validation_error", self.extension.transcribe, b"audio-bytes", "video/mp4")
        self.refused("validation_error", self.extension.transcribe, b"audio-bytes", "audio/webm", "english")
        self.assertEqual(self.client.recordings, [])


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.sent, self.answers = [], []
        self.client = OpenRouterClient(send=self.send)

    def send(self, method, path, **options):
        self.sent.append(NS(method=method, path=path, **options))
        return self.answers.pop(0)

    def test_a_code_is_traded_for_a_key_without_any_key_in_the_request(self):
        self.answers.append(Answer(200, {"key": KEY}))
        self.assertEqual(self.client.exchange(CODE, "verifier"), KEY)
        request, = self.sent
        self.assertEqual((request.method, request.path), ("POST", "/api/v1/auth/keys"))
        self.assertEqual(request.body, {"code": CODE, "code_verifier": "verifier", "code_challenge_method": "S256"})
        self.assertFalse(hasattr(request, "key"))
        self.answers.append(Answer(403, {"error": {"message": "Invalid code"}}))
        with self.assertRaises(DomainError) as caught:
            self.client.exchange(CODE, "verifier")
        self.assertEqual(caught.exception.code, "openrouter_key_refused")
        self.assertNotIn("Press Connect", caught.exception.message)

    def test_the_keys_limit_and_use_are_read_with_the_key(self):
        self.answers.append(Answer(200, {"data": {"label": "made-up label", "limit": 10, "limit_remaining": 7.5, "usage": 2.5,
                                                  "is_free_tier": False}}))
        self.assertEqual(self.client.key_info(KEY), {"limit_usd": 10, "remaining_usd": 7.5, "used_usd": 2.5, "free_tier": False})
        self.assertEqual((self.sent[0].path, self.sent[0].key), ("/api/v1/key", KEY))
        self.answers.append(Answer(200, {"data": {"limit": None, "limit_remaining": None, "usage": 0}}))
        self.assertEqual(self.client.key_info(KEY)["limit_usd"], None)
        self.answers.append(Answer(401, {"error": {"message": "No auth"}}))
        with self.assertRaises(DomainError) as caught:
            self.client.key_info(KEY)
        self.assertEqual(caught.exception.code, "openrouter_key_refused")

    def test_a_recording_is_uploaded_as_a_form_with_the_model_and_its_text_and_cost_come_back(self):
        self.answers.append(Answer(200, {"text": " hello there ", "usage": {"seconds": 3.2, "cost": 0.0004}}))
        answer = self.client.transcribe(KEY, b"\x00\x01audio", media_type="audio/mp4", model="openai/whisper-1", language="en",
                                        provider="groq")
        self.assertEqual(answer, {"text": "hello there", "cost_usd": 0.0004, "seconds": 3.2})
        request, = self.sent
        self.assertEqual((request.method, request.path, request.key), ("POST", "/api/v1/audio/transcriptions", KEY))
        boundary = request.content_type.split("boundary=", 1)[1]
        self.assertTrue(request.content_type.startswith("multipart/form-data;"))
        self.assertIn(b'name="model"\r\n\r\nopenai/whisper-1\r\n', request.data)
        self.assertIn(b'name="language"\r\n\r\nen\r\n', request.data)
        self.assertIn(b'name="provider"\r\n\r\n{"order":["groq"]}\r\n', request.data)
        self.assertIn(b'name="file"; filename="recording.m4a"\r\nContent-Type: audio/mp4\r\n\r\n\x00\x01audio\r\n', request.data)
        self.assertTrue(request.data.endswith(f"--{boundary}--\r\n".encode()))

    def test_openrouters_refusals_are_explained(self):
        for status, body, words in ((401, {}, "did not accept the saved key"), (402, {}, "balance is too low"),
                                    (400, {"error": {"message": "Audio too  short"}}, "Audio too short"),
                                    (500, "oops", "Try again in a moment")):
            self.answers.append(Answer(status, body))
            with self.assertRaises(DomainError) as caught:
                self.client.transcribe(KEY, b"audio", media_type="audio/webm", model="openai/whisper-1")
            self.assertEqual(caught.exception.code, "operation_unavailable")
            self.assertIn(words, caught.exception.message)

    def test_a_form_upload_has_one_part_per_field_and_the_file_last(self):
        content_type, body = multipart({"model": "m"}, file_name="recording.webm", file_type="audio/webm", file_bytes=b"abc",
                                       boundary="edge")
        self.assertEqual(content_type, "multipart/form-data; boundary=edge")
        self.assertEqual(body, b'--edge\r\nContent-Disposition: form-data; name="model"\r\n\r\nm\r\n'
                               b'--edge\r\nContent-Disposition: form-data; name="file"; filename="recording.webm"\r\n'
                               b"Content-Type: audio/webm\r\n\r\nabc\r\n--edge--\r\n")


if __name__ == "__main__":
    unittest.main()
