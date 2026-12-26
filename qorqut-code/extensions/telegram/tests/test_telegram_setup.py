"""Setting Telegram up from the card or with Ordubashy's ``telegram_setup``, and nothing before that.

A stand-in Telegram client (``getMe`` and a long poll), a stand-in host and the extension's own private folder on a
temporary instance root: nothing here reaches Telegram, a browser or the live installation. The extension's status reads the
private folder alone, so the dormant, the pairing, the ready and the damaged state are each checked on the files.
"""
from contextlib import nullcontext
import json
import logging
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from qorqut_operations.contracts import DomainError
from qorqut.extension_private import PrivateFolder
from qorqut.extensions import SetupStart, SetupStatus
from qorqut.private_files import require_private_directory, write_private_file
from qorqut_telegram import setup as linking
from qorqut_telegram.config import load_config, parse_config
from qorqut_telegram.extension import create
from qorqut_telegram.setup import Setup, Handler, SetUpTool

ROOT = Path(tempfile.mkdtemp(prefix="telegram-setup-"))     # one private root for the whole file
OWNER = 1234567                                             # the owner's Telegram user id
OWNER_PRINCIPAL = "11111111-1111-4111-8111-111111111111"
INSTALLATION = "22222222-2222-4222-8222-222222222222"
AGENT = "33333333-3333-4333-8333-333333333333"
ORIGIN = "http://qorqut.test:1071"
TOKEN = f"{424242}:AAH-abcdefghijklmnopqrstuvwxyz012345"
ME = {"id": 424242, "is_bot": True, "username": "example_owner_bot", "first_name": "Qorqbot"}


class FakeTelegram:
    """The injected client. It answers ``getMe`` and hands out the updates the test queued, and records every call: no
    request of it leaves this process."""

    def __init__(self, token):
        self.token, self.me = token, dict(ME)
        self.updates, self.calls = [], []
        self.failing = None

    def get_me(self):
        self.calls.append("get_me")
        if self.failing is not None:
            raise self.failing
        return self.me

    def get_updates(self, offset, timeout, allowed_updates=()):
        self.calls.append(("get_updates", offset, tuple(allowed_updates)))
        for _ in range(20):
            if self.updates:
                break
            time.sleep(0.005)
        return [self.updates.pop(0)] if self.updates else []


class FakeBridge:
    def __init__(self):
        self.starts, self.stops, self.token_refused = 0, 0, None

    def start(self):
        self.starts += 1

    def stop(self, timeout=5):
        self.stops += 1


class FakeHost:
    def __init__(self, *, agent=AGENT, origin=ORIGIN, installation=None):
        self.agent, self.origin = agent, origin
        self.installation_record = installation or {
            "installation_id": INSTALLATION, "owner_principal_id": OWNER_PRINCIPAL}

    def installation(self):
        return dict(self.installation_record)

    def coordinator(self):
        return self.agent

    def dashboard_origin(self):
        return self.origin


class Clock:
    def __init__(self, seconds=1000.0):
        self.seconds = seconds

    def __call__(self):
        return self.seconds

    def advance(self, seconds):
        self.seconds += seconds


class Captured(logging.Handler):
    """Every message the extension's own loggers emit, so a test can say no token is in one."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def start_update(update_id, user_id, code, *, chat_type="private", chat_id=None, is_bot=False, text=None):
    """One raw Telegram update: a message from ``user_id`` in a chat of ``chat_type``, carrying ``/start <code>``."""
    return {"update_id": update_id, "message": {
        "message_id": update_id + 100, "date": 1_700_000_000,
        "chat": {"id": user_id if chat_id is None else chat_id, "type": chat_type},
        "from": {"id": user_id, "is_bot": is_bot, "first_name": "Owner"},
        "text": f"/start {code}" if text is None else text}}


def wait_until(check, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    raise AssertionError("condition not reached")


def pairing_threads():
    return [thread for thread in threading.enumerate() if thread.name == "telegram-pairing" and thread.is_alive()]


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="instance-", dir=ROOT)).resolve()
        self.folder = PrivateFolder(self.root, "telegram")
        self.telegram = FakeTelegram(TOKEN)
        self.bridge = FakeBridge()
        self.host = FakeHost()
        self.clock = Clock()
        self.setup = Setup(self.folder, self.bridge, self.host, client_factory=lambda token: self.telegram,
                           clock=self.clock)
        self.handler = Handler(self.setup)
        self.logs = Captured()
        for name in ("qorqut_telegram", ""):
            logging.getLogger(name).addHandler(self.logs)
            self.addCleanup(logging.getLogger(name).removeHandler, self.logs)
        self.addCleanup(self.setup.stop, 1)

    def link(self):
        """The link the card shows while pairing, with its one-time code."""
        link = self.handler.status().link
        self.assertTrue(link and link.startswith("https://t.me/example_owner_bot?start="), link)
        return link

    def code(self):
        return self.link().split("start=", 1)[1]

    def press(self, update_id, code, **options):
        """The owner presses Start on the device that has Telegram."""
        self.telegram.updates.append(start_update(update_id, OWNER, code, **options))

    def saved_config(self):
        raw = self.folder.read("config.json")
        self.assertIsNotNone(raw)
        return json.loads(raw)

    def notes(self):
        """Every text a refusal or a note could have carried."""
        return [self.handler.status().note, json.dumps(self.handler.status().note)]


class DormantTests(unittest.TestCase):
    """Selected and installed, Telegram reads nothing, starts nothing and contacts nothing."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="instance-", dir=ROOT)).resolve()
        self.telegram = FakeTelegram(TOKEN)
        self.registered = []

    def runtime(self):
        from qorqut.extensions import ExtensionSet
        registry = NS(register=lambda descriptor: self.registered.append(descriptor))
        application = NS(current_context=lambda ctx, uow: ctx)
        return NS(database=NS(read=lambda: nullcontext(NS())), application=application,
                  paths=NS(instance_root=self.root), registry=registry, require_authority=lambda: None,
                  reminders=NS(legacy=NS()), extension_private=lambda ext_id: PrivateFolder(self.root, ext_id),
                  extensions={}, selection=ExtensionSet(()))

    def test_an_empty_configuration_only_and_any_other_is_refused(self):
        self.assertEqual(create().id, "telegram")
        self.assertEqual(create({}).id, "telegram")
        for config in ({"bot_token": "x"}, {"a": 1}, [], "x"):
            with self.subTest(config=config):
                with self.assertRaises(DomainError) as failure:
                    create(config)
                self.assertIn("empty configuration", failure.exception.message)

    def test_installing_reads_no_file_starts_nothing_and_contacts_nothing(self):
        from qorqut_telegram.extension import Telegram
        extension = Telegram()
        extension.install(self.runtime())
        # No file and no folder: the private part is made by its first write, and nothing wrote one.
        self.assertFalse(os.path.lexists(self.root / "private"))
        self.assertEqual(pairing_threads(), [])
        # The set-up tool and every other tool are declared, and the status reads the folder alone.
        self.assertIn("telegram_setup", [descriptor.name for descriptor in self.registered])
        self.assertEqual(extension.handler.status(), SetupStatus("not_set_up", linking.NOT_SET_UP))
        self.assertEqual(self.telegram.calls, [])
        # The service is declared and starts nothing by itself.
        services = extension.services()
        self.assertEqual([service.name for service in services], ["telegram"])
        self.assertIs(services[0].service, extension.setup)
        self.assertEqual((extension.bridge.config.enabled, extension.bridge.config.chats), (False, ()))
        self.assertIs(extension.setup_handler(), extension.handler)
        self.assertEqual(extension.create if False else extension.id, "telegram")

    def test_the_configuration_variable_is_not_read_any_more(self):
        # A file the variable names is left alone: only the extension's own private folder is read.
        elsewhere = Path(tempfile.mkdtemp(prefix="config-", dir=ROOT)).resolve()
        require_private_directory(elsewhere, create=True)
        write_private_file(elsewhere, "config.json", b'{"version": 1, "enabled": false}')
        variables = {"QORQUT_TELEGRAM_CONFIG_FILE": str(elsewhere / "config.json")}
        previous = {name: os.environ.get(name) for name in variables}
        os.environ.update(variables)
        self.addCleanup(lambda: [os.environ.pop(name, None) if value is None else os.environ.__setitem__(name, value)
                                 for name, value in previous.items()])
        self.assertFalse(load_config().enabled)
        from qorqut_telegram.bridge import TelegramBridge
        bridge = object.__new__(TelegramBridge)
        bridge.config_path = None
        self.assertIsNone(bridge._selected_path())


class TokenHandInTests(Base):
    def setUp(self):
        super().setUp()
        self.tool = SetUpTool(NS(database=NS(read=lambda: nullcontext(NS()))), self.setup)
        self.tool.caller = lambda ctx, uow: AGENT

    def hand_in(self, token, key="call-1"):
        """The tool's own way in: the arguments are held, then the set-up takes them, then the outcome is answered."""
        held = self.tool.hold({"bot_token": token})
        self.assertNotIn(token, json.dumps(held))
        plan = NS(arguments=held, payload_hash=key)
        self.tool.external(None, plan)
        return self.tool.apply(None, plan, None)

    def test_the_tool_hands_the_token_in_and_saves_it_privately(self):
        answer = self.hand_in(TOKEN)
        self.assertEqual(answer["state"], "setting_up")
        self.assertEqual(TOKEN, self.folder.read("bot.token").decode())
        self.assertEqual(stat.S_IMODE(os.stat(self.folder.path).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.folder.path / "bot.token").st_mode), 0o600)
        # Pairing started: the same link the card reads, and the code is in it, not in the note.
        self.assertEqual(answer["link"], self.link())
        self.assertNotIn(self.code(), self.handler.status().note)
        self.assertEqual([call for call in self.telegram.calls if call == "get_me"], ["get_me"])

    def test_the_same_arguments_are_held_under_the_same_reference(self):
        self.assertEqual(self.tool.hold({"bot_token": TOKEN}), self.tool.hold({"bot_token": TOKEN}))
        self.assertNotEqual(self.tool.hold({"bot_token": TOKEN + "9"}), self.tool.hold({"bot_token": TOKEN}))

    def test_the_owner_can_paste_the_token_on_the_card(self):
        answer = self.handler.accept({"bot_token": TOKEN})
        self.assertEqual(answer, SetupStatus("setting_up", linking.PAIRING, link=self.link()))
        self.assertEqual(TOKEN, self.folder.read("bot.token").decode())
        self.press(1, self.code())
        wait_until(lambda: self.handler.status().state == "ready")
        self.assertEqual(self.bridge.starts, 0)      # nothing started the bridge: the host's gate does that

    def test_the_token_is_never_in_a_result_a_note_an_error_or_a_log_line(self):
        answer = self.hand_in(TOKEN)
        self.press(1, self.code())
        wait_until(lambda: self.handler.status().state == "ready")
        texts = [json.dumps(answer), self.handler.status().note, self.saved_config().__str__()]
        texts += self.notes() + [self.setup._status().__str__(), self.tool.outcomes.__str__()]
        for text in texts:
            self.assertNotIn(TOKEN, text)
        for line in self.logs.lines:
            self.assertNotIn(TOKEN, line)
        # The held values are gone from memory after the set-up took them.
        self.assertEqual(self.tool.held, {})
        # A refused hand-in names no value either: a fresh set-up says the fixed sentence, and logs nothing of the token.
        folder = PrivateFolder(Path(tempfile.mkdtemp(prefix="instance-", dir=ROOT)).resolve(), "telegram")
        fresh = Setup(folder, FakeBridge(), FakeHost(), client_factory=lambda token: self.telegram, clock=Clock())
        with self.assertRaises(DomainError) as failure:
            fresh.accept({"bot_token": "123:not-a-token"})
        self.assertEqual(failure.exception.message, linking.BAD_TOKEN)
        self.assertNotIn(TOKEN, failure.exception.message)
        for line in self.logs.lines:
            self.assertNotIn("123:not-a-token", line)

    def test_a_token_telegram_refuses_saves_nothing(self):
        self.telegram.me = {**ME, "id": 999}        # another bot's token
        with self.assertRaises(DomainError) as failure:
            self.setup.accept({"bot_token": TOKEN})
        self.assertEqual(failure.exception.message, linking.BAD_TOKEN)
        self.assertFalse(self.folder.exists("bot.token"))
        self.assertEqual(self.handler.status(), SetupStatus("not_set_up", linking.NOT_SET_UP))
        # A token the client cannot check at all is the same plain refusal.
        self.telegram.failing = RuntimeError("connection refused")
        with self.assertRaises(DomainError) as failure:
            self.setup.accept({"bot_token": TOKEN})
        self.assertEqual(failure.exception.message, linking.BAD_TOKEN)
        self.assertIn("connection refused", str(self.telegram.failing))     # its own text is never passed on
        self.assertNotIn("connection refused", failure.exception.message)

    def test_a_bot_without_a_username_cannot_be_linked(self):
        self.telegram.me = {"id": 424242, "is_bot": True}
        with self.assertRaises(DomainError) as failure:
            self.setup.accept({"bot_token": TOKEN})
        self.assertEqual(failure.exception.message, linking.NO_USERNAME)
        self.assertFalse(self.folder.exists("bot.token"))


class PairingTests(Base):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.handler.accept({"bot_token": TOKEN}).state, "setting_up")

    def test_the_owner_presses_start_and_the_private_configuration_is_written(self):
        code = self.code()
        self.press(7, code)
        wait_until(lambda: self.handler.status().state == "ready")
        saved = self.saved_config()
        self.assertEqual(saved["enabled"], True)
        self.assertEqual(saved["version"], 1)
        self.assertEqual(saved["owner_telegram_user_id"], OWNER)
        self.assertEqual(saved["expected_bot_id"], 424242)
        self.assertEqual(saved["expected_installation_id"], INSTALLATION)
        self.assertEqual(saved["expected_owner_principal_id"], OWNER_PRINCIPAL)
        self.assertEqual(saved["dashboard_origin"], ORIGIN)
        self.assertEqual(saved["chats"], {
            "ordubashy": {"chat_id": OWNER, "type": "private", "agent_id": AGENT},
            "signoffs": {"chat_id": OWNER, "type": "private"},
            "urgent": {"chat_id": OWNER, "type": "private"}})
        self.assertEqual(saved["program_gateway"], {"enabled": False, "socket_path": None, "producers": []})
        self.assertEqual(Path(saved["bot_token_file"]), self.folder.path / "bot.token")
        self.assertTrue(Path(saved["bot_token_file"]).is_absolute())
        # It reads back as exactly what the bridge expects, and the three names share the owner's own private chat.
        config = parse_config(saved, require_complete=True)
        self.assertTrue(config.enabled)
        self.assertEqual(config.shared_chat, OWNER)
        self.assertEqual(config.chat("signoffs").destination, (OWNER, None))
        # Private folder and files: 0700 and 0600, and the status is ready with its own sentence.
        self.assertEqual(stat.S_IMODE(os.stat(self.folder.path).st_mode), 0o700)
        for name in ("bot.token", "config.json"):
            self.assertEqual(stat.S_IMODE(os.stat(self.folder.path / name).st_mode), 0o600, name)
        self.assertEqual(self.handler.status(), SetupStatus("ready", linking.READY))
        self.bridge.token_refused = True
        self.assertEqual(self.handler.status(), SetupStatus("ready", linking.TOKEN_REFUSED))
        self.bridge.token_refused = False
        self.assertIsNone(self.handler.status().link)
        # The pairing poller ended; the host's gate is what starts the bridge.
        wait_until(lambda: pairing_threads() == [])
        self.assertEqual(self.bridge.starts, 0)

    def test_a_wrong_code_a_group_and_a_bot_are_ignored(self):
        code = self.code()
        self.press(1, code + "x")                                   # another code
        self.press(2, code, chat_type="supergroup", chat_id=-100123)  # a group
        self.press(3, code, is_bot=True)                             # a bot
        self.press(4, code, text="/start")                           # no code
        self.press(5, code, text=f"/start {code} extra")             # not the exact press
        time.sleep(0.2)
        self.assertEqual(self.handler.status().state, "setting_up")
        self.assertFalse(self.folder.exists("config.json"))
        self.press(6, code)
        wait_until(lambda: self.handler.status().state == "ready")

    def test_a_code_that_runs_out_goes_back_to_not_set_up_with_the_token_kept(self):
        wait_until(lambda: len(self.telegram.calls) > 1)             # the poller running
        self.clock.advance(linking.CODE_SECONDS + 1)
        self.assertEqual(self.handler.status(), SetupStatus("not_set_up", linking.EXPIRED))
        self.assertEqual(TOKEN, self.folder.read("bot.token").decode())
        self.assertFalse(self.folder.exists("config.json"))
        self.assertEqual(self.telegram.calls[-1][2], ("message",))    # the pairing waits for plain messages only
        wait_until(lambda: pairing_threads() == [])

    def test_a_second_start_keeps_the_code_the_owner_may_already_have(self):
        first = self.link()
        self.assertEqual(self.handler.start(SetupStart("owner")).link, first)
        self.assertEqual(self.link(), first)

    def test_cancel_stops_the_pairing_and_keeps_the_token(self):
        self.handler.cancel()
        wait_until(lambda: pairing_threads() == [])
        self.assertEqual(self.handler.status(), SetupStatus("not_set_up", linking.TOKEN_SAVED))
        self.assertEqual(TOKEN, self.folder.read("bot.token").decode())
        self.assertFalse(self.folder.exists("config.json"))

    def test_a_saved_token_whose_pairing_expired_starts_again_without_the_token_again(self):
        self.clock.advance(linking.CODE_SECONDS + 1)
        self.assertEqual(self.handler.status().state, "not_set_up")
        wait_until(lambda: pairing_threads() == [])     # the expired pairing's poller ends before the next code
        self.handler.start(SetupStart("owner"))
        self.assertEqual(self.handler.status().state, "setting_up")
        self.press(1, self.code())
        wait_until(lambda: self.handler.status().state == "ready")

    def test_disconnect_puts_the_private_files_away_and_keeps_them(self):
        self.press(1, self.code())
        wait_until(lambda: self.handler.status().state == "ready")
        self.assertEqual(self.handler.disconnect(), SetupStatus("not_set_up", linking.DISCONNECTED))
        self.assertEqual(self.bridge.stops, 1)
        self.assertFalse(self.folder.exists("config.json"))
        self.assertFalse(self.folder.exists("bot.token"))
        moved = [path for path in self.folder.path.iterdir() if path.name.startswith("disconnected-")]
        self.assertEqual(len(moved), 1)
        self.assertEqual(stat.S_IMODE(os.stat(moved[0]).st_mode), 0o700)
        self.assertEqual(sorted(path.name for path in moved[0].iterdir()), ["bot.token", "config.json"])
        self.assertEqual(stat.S_IMODE(os.stat(moved[0] / "bot.token").st_mode), 0o600)
        self.assertEqual(json.loads((moved[0] / "config.json").read_text())["enabled"], True)
        # A later set-up starts from nothing.
        self.assertEqual(self.handler.accept({"bot_token": TOKEN}).state, "setting_up")


class StartRefusalTests(Base):
    def test_a_set_up_that_is_done_is_left_as_it_is(self):
        self.setup.accept({"bot_token": TOKEN})
        self.press(1, self.code())
        wait_until(lambda: self.handler.status().state == "ready")
        self.assertEqual(self.handler.start(SetupStart("owner")).state, "ready")
        with self.assertRaises(DomainError) as failure:
            self.setup.accept({"bot_token": TOKEN})
        self.assertEqual(failure.exception.message, linking.ALREADY_SET_UP)
        self.assertEqual(self.handler.start(SetupStart("ordubashy", agent_id=AGENT)).state, "ready")

    def test_starting_without_a_token_refuses_with_its_own_sentence(self):
        with self.assertRaises(DomainError) as failure:
            self.handler.start(SetupStart("owner"))
        self.assertEqual(failure.exception.message, linking.NO_TOKEN)
        self.assertEqual(self.handler.status().state, "not_set_up")
        self.assertEqual(self.telegram.calls, [])

    def test_no_dashboard_address_refuses_the_pairing_and_keeps_the_token(self):
        self.host.origin = None
        with self.assertRaises(DomainError) as failure:
            self.handler.accept({"bot_token": TOKEN})
        self.assertEqual(failure.exception.message, linking.NO_ORIGIN)
        self.assertEqual(TOKEN, self.folder.read("bot.token").decode())
        self.assertEqual(self.handler.status(), SetupStatus("not_set_up", linking.TOKEN_SAVED))
        self.assertFalse(self.folder.exists("config.json"))

    def test_no_ordubashy_and_no_installation_record_refuse_the_pairing(self):
        self.host.agent = None
        with self.assertRaises(DomainError) as failure:
            self.setup.accept({"bot_token": TOKEN})
        self.assertEqual(failure.exception.message, linking.NOT_READY)
        self.host.agent, self.host.installation_record = AGENT, {}
        with self.assertRaises(DomainError) as failure:
            self.setup.accept({"bot_token": TOKEN})
        self.assertEqual(failure.exception.message, linking.NO_INSTALLATION)

    def test_ordubashy_cannot_start_a_set_up_that_is_not_his(self):
        self.setup.accept({"bot_token": TOKEN})
        with self.assertRaises(DomainError) as failure:
            self.handler.start(SetupStart("ordubashy", agent_id=OWNER_PRINCIPAL))
        self.assertEqual(failure.exception.message, linking.NOT_ORDUBASHY)


class DamagedTests(Base):
    def test_a_configuration_that_does_not_parse_needs_attention_and_start_puts_it_aside(self):
        self.setup.accept({"bot_token": TOKEN})
        self.press(1, self.code())
        wait_until(lambda: self.handler.status().state == "ready")
        self.folder.write("config.json", b"{not json")
        status = self.handler.status()
        self.assertEqual(status.state, "needs_attention")
        self.assertIn("JSON", status.note)
        self.assertEqual(self.handler.start(SetupStart("owner")).state, "setting_up")
        moved = [path for path in self.folder.path.iterdir() if path.name.startswith("damaged-")]
        self.assertEqual(len(moved), 1)
        self.assertFalse(self.folder.exists("config.json"))
        self.press(2, self.code())
        wait_until(lambda: self.handler.status().state == "ready")

    def test_a_token_file_that_is_not_a_token_needs_attention(self):
        self.folder.write("bot.token", b"not a token")
        self.assertEqual(self.handler.status(), SetupStatus("needs_attention", linking.DAMAGED))

    def test_a_carried_set_up_with_its_own_chats_does_not_say_they_share_one(self):
        # An installation carried over with a forum group keeps its topics; the note must not claim one shared chat.
        self.folder.write("bot.token", b"424242:" + b"A" * 35)
        self.folder.write("config.json", json.dumps(
            {**FingerprintTests.LIVE, "bot_token_file": str(self.folder.path / "bot.token")}).encode())
        self.assertEqual(self.handler.status(), SetupStatus("ready", linking.READY_OWN_CHATS))


class FingerprintTests(unittest.TestCase):
    """A configuration moved into the private folder keeps the fingerprint the bridge froze its work under."""

    LIVE = {
        "version": 1, "enabled": True, "bot_token_file": "/home/owner/.config/qorqut/telegram/bot-token",
        "owner_telegram_user_id": 1234567, "expected_bot_id": 424242,
        "expected_installation_id": INSTALLATION, "expected_owner_principal_id": OWNER_PRINCIPAL,
        "dashboard_origin": ORIGIN, "activation_at": "2026-01-01T00:00:00.000000Z",
        "chats": {
            "ordubashy": {"chat_id": -1001000000001, "type": "supergroup", "message_thread_id": 1001, "agent_id": AGENT},
            "signoffs": {"chat_id": -1001000000001, "type": "supergroup", "message_thread_id": 1002},
            "urgent": {"chat_id": -1001000000001, "type": "supergroup", "message_thread_id": 1003}},
        "program_gateway": {"enabled": False, "socket_path": None, "producers": []},
    }

    def test_the_same_values_in_the_private_folder_give_the_same_fingerprint(self):
        root = Path(tempfile.mkdtemp(prefix="fingerprint-", dir=ROOT)).resolve()
        elsewhere = root / "before"
        require_private_directory(elsewhere, create=True)
        write_private_file(elsewhere, "config.json", json.dumps(self.LIVE).encode())
        folder = PrivateFolder(root, "telegram")
        folder.write("config.json", json.dumps(self.LIVE, indent=2).encode())
        before = load_config(elsewhere / "config.json", require_complete=True)
        after = load_config(folder.path / "config.json", require_complete=True)
        self.assertEqual(before.binding_fingerprint(), after.binding_fingerprint())
        self.assertEqual(before.chats, after.chats)
        self.assertEqual(before.activation_at, after.activation_at)

    def test_the_owner_private_chat_configuration_is_a_binding_of_its_own(self):
        shared = {**self.LIVE, "chats": {"ordubashy": {"chat_id": OWNER, "type": "private", "agent_id": AGENT},
                                         "signoffs": {"chat_id": OWNER, "type": "private"},
                                         "urgent": {"chat_id": OWNER, "type": "private"}},
                  "owner_telegram_user_id": OWNER}
        forum = parse_config(self.LIVE, require_complete=True)
        owner_dm = parse_config(shared, require_complete=True)
        self.assertEqual(owner_dm.shared_chat, OWNER)
        self.assertIsNone(forum.shared_chat)
        self.assertNotEqual(forum.binding_fingerprint(), owner_dm.binding_fingerprint())


if __name__ == "__main__":
    unittest.main()