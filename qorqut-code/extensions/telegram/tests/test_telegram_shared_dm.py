"""The one private chat that carries all three names, and the two layouts it must not touch.

A new installation links Ordubashy, Signoffs and Urgent Notifications to the owner's own Telegram chat: there is no group
and no topic. These tests read what the configuration accepts, where an owner message goes in that chat, and what the
remote verification makes of a private chat. A stand-in provider stands in for Telegram; nothing leaves this process.
"""
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
import unittest

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.storage.database import Database
from qorqut.composition.assembly import host_assembly
from qorqut.extensions import ExtensionSet
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut_system import private_files

from telegram_store import StoredTelegram
from qorqut_telegram import store
from qorqut_telegram.bridge import TelegramBridge
from qorqut_telegram.config import ChatBinding, TelegramConfig, parse_config
from qorqut_telegram.poller import poll_once

NOW = "2026-11-01T09:00:00.000000Z"
PAST = "2026-10-01T09:00:00.000000Z"
OWNER_USER = 123          # the owner's Telegram user id: also the chat id of the owner's private chat
AGENT = "00000000-0000-4000-8000-0000000000a1"


def data(*, chats=None, **extra):
    """One private configuration, as the set-up writes it, with anything a test changes."""
    base = {"version": 1, "enabled": True, "bot_token_file": "/private/telegram/bot.token",
            "owner_telegram_user_id": OWNER_USER, "expected_bot_id": 10,
            "expected_installation_id": "00000000-0000-4000-8000-0000000000i1".replace("i", "1"),
            "expected_owner_principal_id": "00000000-0000-4000-8000-0000000000p1".replace("p", "1"),
            "dashboard_origin": "http://qorqut.test:1071", "activation_at": PAST,
            "chats": chats if chats is not None else {
                "ordubashy": {"chat_id": OWNER_USER, "type": "private", "agent_id": AGENT},
                "signoffs": {"chat_id": OWNER_USER, "type": "private"},
                "urgent": {"chat_id": OWNER_USER, "type": "private"}},
            "program_gateway": {"enabled": False, "socket_path": None, "producers": []}}
    return {**base, **extra}


class SharedChatConfigTests(unittest.TestCase):
    def parse(self, **options):
        return parse_config(data(**options), require_complete=True)

    def test_the_three_names_on_the_owner_s_own_private_chat_are_one_destination(self):
        config = self.parse()
        self.assertEqual(config.shared_chat, OWNER_USER)
        self.assertEqual([chat.name for chat in config.chats], ["ordubashy", "signoffs", "urgent"])
        for name in ("ordubashy", "signoffs", "urgent"):
            self.assertEqual((config.chat(name).chat_id, config.chat(name).destination), (OWNER_USER, (OWNER_USER, None)))
            self.assertTrue(config.is_shared(config.chat(name)))
        # A message anywhere in that chat is in every name's place, and its own name says which one it belongs to.
        self.assertTrue(store.in_place({"chat_id": OWNER_USER, "message_thread_id": None}, config.chat("urgent")))
        self.assertTrue(store.at_destination({"chat_name": "signoffs", "chat_id": OWNER_USER, "message_thread_id": None},
                                             config.chat("ordubashy"), shared=True))
        self.assertFalse(store.at_destination({"chat_name": "signoffs", "chat_id": OWNER_USER, "message_thread_id": None},
                                              config.chat("ordubashy")))
        # A stored row is found again by its own name, not only by its place.
        self.assertEqual(config.destination(OWNER_USER, None, "signoffs").name, "signoffs")
        self.assertEqual(config.destination(OWNER_USER, None).name, "ordubashy")
        self.assertIsNone(config.destination(OWNER_USER, 1001, "signoffs"))

    def test_the_other_shapes_are_refused(self):
        private = {"ordubashy": {"chat_id": OWNER_USER, "type": "private", "agent_id": AGENT},
                   "signoffs": {"chat_id": OWNER_USER, "type": "private"},
                   "urgent": {"chat_id": OWNER_USER, "type": "private"}}
        cases = {
            "two names on one private chat": {"ordubashy": private["ordubashy"], "signoffs": private["signoffs"],
                                              "urgent": {"chat_id": -100123, "type": "supergroup"}},
            "a private chat that is not the owner's": {"ordubashy": {"chat_id": 999, "type": "private", "agent_id": AGENT},
                                                       "signoffs": {"chat_id": 999, "type": "private"},
                                                       "urgent": {"chat_id": 999, "type": "private"}},
            "topics on the shared chat": {"ordubashy": {"chat_id": OWNER_USER, "type": "private", "message_thread_id": 1,
                                                        "agent_id": AGENT},
                                          "signoffs": {"chat_id": OWNER_USER, "type": "private", "message_thread_id": 2},
                                          "urgent": {"chat_id": OWNER_USER, "type": "private", "message_thread_id": 3}},
            "a group without topics": {"ordubashy": {"chat_id": -100123, "type": "supergroup", "agent_id": AGENT},
                                       "signoffs": {"chat_id": -100123, "type": "supergroup"},
                                       "urgent": {"chat_id": -100123, "type": "supergroup"}},
            "one topic twice": {"ordubashy": {"chat_id": -100123, "type": "supergroup", "message_thread_id": 1,
                                              "agent_id": AGENT},
                                "signoffs": {"chat_id": -100123, "type": "supergroup", "message_thread_id": 1},
                                "urgent": {"chat_id": -100123, "type": "supergroup", "message_thread_id": 1}},
        }
        for name, chats in cases.items():
            with self.subTest(name):
                with self.assertRaises(DomainError) as failure:
                    parse_config(data(chats=chats), require_complete=True)
                self.assertEqual(failure.exception.code, "invalid_configuration")

    def test_the_live_forum_group_and_three_separate_chats_are_unchanged(self):
        forum = parse_config(data(chats={
            "ordubashy": {"chat_id": -1001000000001, "type": "supergroup", "message_thread_id": 1001, "agent_id": AGENT},
            "signoffs": {"chat_id": -1001000000001, "type": "supergroup", "message_thread_id": 1002},
            "urgent": {"chat_id": -1001000000001, "type": "supergroup", "message_thread_id": 1003}}), require_complete=True)
        self.assertIsNone(forum.shared_chat)
        self.assertEqual([chat.destination for chat in forum.chats],
                         [(-1001000000001, 1001), (-1001000000001, 1002), (-1001000000001, 1003)])
        self.assertFalse(forum.is_shared(forum.chat("ordubashy")))
        self.assertEqual(forum.destination(-1001000000001, 1002).name, "signoffs")
        # One private chat for Ordubashy, a whole group for Signoffs and a channel for the notices: three destinations.
        separate = parse_config(data(chats={
            "ordubashy": {"chat_id": OWNER_USER, "type": "private", "agent_id": AGENT},
            "signoffs": {"chat_id": -1002000000003, "type": "supergroup"},
            "urgent": {"chat_id": -1002000000002, "type": "channel"}}), require_complete=True)
        self.assertIsNone(separate.shared_chat)
        self.assertEqual(separate.destination(-1002000000003, None).name, "signoffs")
        self.assertEqual(separate.destination(-1002000000002, None).name, "urgent")
        self.assertFalse(separate.is_shared(separate.chat("ordubashy")))


class FakeApi:
    """A stand-in provider: the updates a test queued, and the chat and member facts the remote check reads."""

    def __init__(self):
        self.updates, self.calls = [], []
        self.me = {"id": 10, "is_bot": True, "username": "owner_bot"}
        self.webhook = {"url": ""}
        self.chats, self.members = {}, {}

    def get_updates(self, offset, timeout, allowed_updates=()):
        return self.updates

    def get_me(self):
        return self.me

    def get_webhook_info(self):
        return self.webhook

    def get_chat(self, chat_id):
        return self.chats.get(chat_id)

    def get_chat_member(self, chat_id, user_id):
        return self.members.get((chat_id, user_id))


def message(update_id, text, *, chat_id=OWNER_USER, chat_type="private", actor_id=OWNER_USER, reply=None,
            sent_at=NOW):
    """One raw update: the owner's text in the shared private chat, optionally a reply to ``reply``."""
    raw = {"update_id": update_id, "message": {
        "message_id": update_id + 10, "date": int(store.parse(sent_at).timestamp()),
        "chat": {"id": chat_id, "type": chat_type}, "from": {"id": actor_id, "is_bot": False}, "text": text}}
    if reply is not None:
        raw["message"]["reply_to_message"] = {"message_id": reply, "date": 1_700_000_000, "chat": {"id": chat_id, "type": chat_type}}
    return raw


def reaction(update_id, message_id, emoji="👍", *, chat_id=OWNER_USER, actor_id=OWNER_USER, sent_at=NOW):
    return {"update_id": update_id, "message_reaction": {
        "chat": {"id": chat_id, "type": "private"}, "message_id": message_id,
        "user": {"id": actor_id, "is_bot": False}, "date": int(store.parse(sent_at).timestamp()),
        "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": emoji}]}}


class SharedChatFixture(unittest.TestCase):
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
        from qorqut_operations.application.engine import Application
        runtime = NS(database=self.database,
                     application=NS(writer_admission=None, ensure_writes_open=Application.ensure_writes_open),
                     paths=self.paths, extension_registry=NS())
        self.bridge = TelegramBridge(runtime, state_dir=self.root, clock=lambda: store.parse(NOW))
        self.config = TelegramConfig(enabled=True, bot_id=10, installation_id=self.installation,
            owner_principal_id=self.owner, owner_telegram_user_id=OWNER_USER, activation_at=PAST,
            chats=(ChatBinding("ordubashy", OWNER_USER, "private", self.agent),
                   ChatBinding("signoffs", OWNER_USER, "private"), ChatBinding("urgent", OWNER_USER, "private")))
        self.binding = {"generation": 1, "fingerprint": self.config.binding_fingerprint(),
                        "owner": self.owner, "installation": self.installation}
        with self.database.transaction() as uow:
            store.ensure_state(uow, self.config, {"installation_id": self.installation, "owner_principal_id": self.owner}, now=PAST)
        self.bridge.config = self.config
        self.bridge.current_config = lambda: self.config
        self.bridge.check_binding = lambda uow: dict(self.binding)
        self.api = self.bridge.api = FakeApi()

    def use(self, config):
        """Read the store under ``config``: the binding moves as a reconfigured bridge moves it."""
        with self.database.transaction() as uow:
            store.ensure_state(uow, config, {"installation_id": self.installation,
                                             "owner_principal_id": self.owner}, now=PAST)
            state = store.get_state(uow)
        self.bridge.config = config
        self.bridge.current_config = lambda: config
        self.bridge.check_binding = lambda uow: {"generation": state["config_generation"],
                                                 "fingerprint": config.binding_fingerprint(),
                                                 "owner": self.owner, "installation": self.installation}

    def read(self, sql, *args):
        with self.database.read() as uow:
            return [dict(row) for row in uow.connection.execute(sql, args)]

    def run_updates(self, *updates):
        self.api.updates = list(updates)
        self.assertEqual(poll_once(self.bridge), 0.0)
        self.api.updates = []

    def outcome(self, update_id):
        row, = self.read("SELECT state, reason FROM telegram_updates WHERE update_id=?", update_id)
        return row["state"], row["reason"]

    def messages(self):
        return self.read("SELECT * FROM telegram_messages WHERE direction='inbound' ORDER BY rowid")

    def post(self, text="A Signoff", *, update_id=900, chat_name="ordubashy"):
        """A stored bot message of one destination in the owner's chat: the parent of a reply, or a reaction's target."""
        with self.database.transaction() as uow:
            return store.insert_message(uow, direction="outbound",
                                        chat=self.config.chat(chat_name), purpose="reply", body=text, now=PAST,
                                        telegram_message_id=update_id)


class SharedChatRoutingTests(SharedChatFixture):
    def test_an_owner_message_goes_to_ordubashy(self):
        self.run_updates(message(1, "Hello"))
        self.assertEqual(self.outcome(1), ("done", None))
        row, = self.messages()
        self.assertEqual((row["chat_name"], row["chat_id"], row["message_thread_id"], row["purpose"]),
                         ("ordubashy", OWNER_USER, None, "owner"))
        self.assertEqual(row["body"], "Hello")

    def test_a_reply_to_a_signoff_post_takes_the_signoff_route(self):
        parent = self.post("A Signoff", update_id=700, chat_name="signoffs")
        self.run_updates(message(1, "Yes, go ahead", reply=parent["telegram_message_id"]))
        # The Signoff route answered, not the Ordubashy one: this reply names no known post, and says so where the
        # Signoffs chat is.
        self.assertEqual(self.outcome(1), ("ignored", "not_a_signoff_reply"))
        self.assertEqual(self.messages(), [])
        notice, = self.read("SELECT chat_name, body FROM telegram_messages WHERE purpose='notice'")
        self.assertEqual(notice["chat_name"], "signoffs")
        self.assertIn("Reply directly to a Signoff post", notice["body"])

    def test_a_reply_to_an_urgent_notice_or_to_ordubashy_is_an_ordubashy_message(self):
        for number, name in ((1, "urgent"), (2, "ordubashy")):
            with self.subTest(name=name):
                parent = self.post(f"A {name} message", update_id=700 + number, chat_name=name)
                self.run_updates(message(number, "What is this?", reply=parent["telegram_message_id"]))
                self.assertEqual(self.outcome(number), ("done", None))
                row = self.messages()[-1]
                self.assertEqual((row["chat_name"], row["purpose"]), ("ordubashy", "owner"))
                self.assertEqual(row["reply_to_telegram_id"], parent["telegram_message_id"])

    def test_the_owner_s_reply_in_the_shared_chat_keeps_the_excerpt_it_answers(self):
        parent = self.post("The build is done", update_id=700, chat_name="ordubashy")
        self.run_updates(message(1, "Good", reply=parent["telegram_message_id"]))
        row = self.messages()[-1]
        self.assertEqual((row["chat_name"], row["reply_to_id"]), ("ordubashy", parent["id"]))
        # What Ordubashy is given quotes the message the owner answered, as a reply inside its own chat does.
        delivered, = self.read("SELECT body FROM agent_messages ORDER BY rowid DESC LIMIT 1")
        self.assertIn(f'[In reply to your earlier message {parent["id"]}: "The build is done"]', delivered["body"])

    def test_a_reaction_is_resolved_through_the_stored_post(self):
        target = self.post("A Signoff post", update_id=700, chat_name="signoffs")
        self.run_updates(reaction(1, target["telegram_message_id"]))
        # It reached the Signoff reaction route (a post row is missing in this store, so it decides nothing here): the
        # bridge did not answer that the chat carries no reaction route.
        self.assertEqual(self.outcome(1), ("ignored", "unknown_post"))
        self.assertEqual(self.read("SELECT * FROM telegram_messages WHERE purpose='notice'"), [])

    def test_three_separate_chats_are_unchanged(self):
        config = TelegramConfig(enabled=True, bot_id=10, installation_id=self.installation,
            owner_principal_id=self.owner, owner_telegram_user_id=OWNER_USER, activation_at=PAST,
            chats=(ChatBinding("ordubashy", OWNER_USER, "private", self.agent),
                   ChatBinding("signoffs", 555, "private"), ChatBinding("urgent", 556, "private")))
        self.use(config)
        self.run_updates(message(1, "Hello"))
        self.assertEqual(self.messages()[-1]["chat_name"], "ordubashy")
        # A message in the Signoffs chat is still a Signoffs reply, and one in a chat that is not configured is not read.
        self.run_updates(message(2, "A reply that names no post", chat_id=555))
        self.assertEqual(self.outcome(2), ("ignored", "not_a_signoff_reply"))
        self.run_updates(message(3, "Who are you?", chat_id=777))
        self.assertEqual(self.outcome(3), ("ignored", "unknown_chat"))


class ForumRoutingTests(SharedChatFixture):
    """An existing installation's forum group with three topics routes exactly as it did."""

    GROUP = -1001000000001

    def setUp(self):
        super().setUp()
        self.forum = TelegramConfig(enabled=True, bot_id=10, installation_id=self.installation,
            owner_principal_id=self.owner, owner_telegram_user_id=OWNER_USER, activation_at=PAST,
            chats=(ChatBinding("ordubashy", self.GROUP, "supergroup", self.agent, 1001),
                   ChatBinding("signoffs", self.GROUP, "supergroup", None, 1002),
                   ChatBinding("urgent", self.GROUP, "supergroup", None, 1003)))
        self.use(self.forum)

    def topic(self, update_id, text, thread, *, reply=None):
        raw = {"update_id": update_id, "message": {
            "message_id": update_id + 10, "date": int(store.parse(NOW).timestamp()),
            "chat": {"id": self.GROUP, "type": "supergroup"}, "from": {"id": OWNER_USER, "is_bot": False},
            "text": text, "message_thread_id": thread, "is_topic_message": True}}
        if reply is not None:
            raw["message"]["reply_to_message"] = {"message_id": reply, "date": 1_700_000_000,
                                                  "chat": {"id": self.GROUP, "type": "supergroup"}}
        return raw

    def post(self, text="A message", *, update_id=700, chat_name="ordubashy"):
        with self.database.transaction() as uow:
            return store.insert_message(uow, direction="outbound", chat=self.forum.chat(chat_name), purpose="reply",
                                        body=text, now=PAST, telegram_message_id=update_id)

    def test_a_message_in_ordubashy_s_topic_is_his(self):
        self.run_updates(self.topic(1, "Hello", 1001))
        self.assertEqual(self.outcome(1), ("done", None))
        row = self.messages()[-1]
        self.assertEqual((row["chat_name"], row["message_thread_id"], row["purpose"]),
                         ("ordubashy", 1001, "owner"))

    def test_a_reply_across_topics_is_still_refused(self):
        parent = self.post("A Signoff", update_id=700, chat_name="signoffs")
        self.run_updates(self.topic(1, "Yes", 1001, reply=parent["telegram_message_id"]))
        self.assertEqual(self.outcome(1), ("ignored", "cross_topic_reply"))
        notice, = self.read("SELECT chat_name, message_thread_id, body FROM telegram_messages WHERE purpose='notice'")
        self.assertEqual((notice["chat_name"], notice["message_thread_id"]), ("ordubashy", 1001))
        self.assertIn("another topic", notice["body"])
        self.assertEqual(self.messages(), [])

    def test_a_reply_in_the_signoffs_topic_takes_the_signoff_route(self):
        parent = self.post("A Signoff", update_id=700, chat_name="signoffs")
        self.run_updates(self.topic(1, "Yes, go ahead", 1002, reply=parent["telegram_message_id"]))
        self.assertEqual(self.outcome(1), ("ignored", "not_a_signoff_reply"))
        notice, = self.read("SELECT chat_name, message_thread_id FROM telegram_messages WHERE purpose='notice'")
        self.assertEqual((notice["chat_name"], notice["message_thread_id"]), ("signoffs", 1002))


class RemoteVerificationTests(SharedChatFixture):
    """A private chat is a person: a username there is the owner's own handle, not a public chat's."""

    def test_the_owner_s_private_chat_verifies_whatever_handle_it_has(self):
        self.api.chats[OWNER_USER] = {"id": OWNER_USER, "type": "private", "first_name": "Owner",
                                      "username": "the_owner", "active_usernames": ["the_owner"]}
        self.assertIsNone(self.bridge.verify_remote(self.api, self.config))

    def test_a_public_group_or_channel_is_still_refused(self):
        group = TelegramConfig(enabled=True, bot_id=10, installation_id=self.installation,
            owner_principal_id=self.owner, owner_telegram_user_id=OWNER_USER, activation_at=PAST,
            chats=(ChatBinding("ordubashy", -100123, "supergroup", self.agent, 1001),
                   ChatBinding("signoffs", -100123, "supergroup", None, 1002),
                   ChatBinding("urgent", -100123, "supergroup", None, 1003)))
        self.api.chats[-100123] = {"id": -100123, "type": "supergroup", "is_forum": True, "username": "public_group"}
        with self.assertRaises(DomainError) as failure:
            self.bridge.verify_remote(self.api, group)
        self.assertEqual(failure.exception.code, "verification_failed")
        self.assertIn("public", failure.exception.message)
        # The same forum without a public handle verifies, with the bot and the owner in it.
        self.api.chats[-100123] = {"id": -100123, "type": "supergroup", "is_forum": True}
        self.api.members[(-100123, 10)] = {"status": "administrator", "can_delete_messages": True}
        self.api.members[(-100123, OWNER_USER)] = {"status": "creator"}
        self.assertIsNone(self.bridge.verify_remote(self.api, group))


if __name__ == "__main__":
    unittest.main()