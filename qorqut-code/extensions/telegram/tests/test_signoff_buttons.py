"""Approve/Reject (Yes/No) buttons on Telegram Signoff posts.

A press is the decision a reaction already records: the same frozen binding, the same owner, the same destination, the same
durable intent and the same first-decision-wins. These tests read the keyboard a post carries, what a press does to the stored
post, and what the owner is told when it is refused. A stand-in provider stands in for Telegram; nothing leaves this process.
"""
from dataclasses import dataclass
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from qorqut_operations import local_time
from qorqut_operations.application.engine import Application
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.signoffs.inputs import validate_form
from qorqut_operations.storage.database import Database

from qorqut.composition.assembly import host_assembly
from qorqut.extensions import ExtensionSet
from qorqut.service.changes import ChangeFeed

from qorqut_telegram import store, tables
from qorqut_telegram.bridge import TelegramBridge
from qorqut_telegram.config import ChatBinding, TelegramConfig
from qorqut_telegram.extension import Telegram
from qorqut_telegram.poller import poll_once
from qorqut_telegram.signoffs import (BROWSER_ACTION_HELP, CARD_HELP, HELP, SignoffBridge, keyboard, tag)

NOW = "2026-11-01T09:00:00.000000Z"
PAST = "2026-10-01T09:00:00.000000Z"
OWNER_USER = 123          # the owner's Telegram user id: also the chat id of the owner's private chat
STRANGER = 999
GROUP = -1001000000002
AGENT = "00000000-0000-4000-8000-0000000000a1"
CARD_ID = "11111111-1111-4111-8111-111111111111"
TAB = "a" * 8 + "-0000-4000-8000-" + "b" * 12 + ":" + "C" * 32
ONLY_OWNER = "Only the owner can decide this."
NOT_CURRENT = "This card is not current."
OUT_OF_DATE = "This card is out of date. Open the Signoffs view."


class ContractTelegram(Telegram):
    """The extension with its contract tables (``qorqut_telegram.tables``), which the adopted store composes."""

    def storage(self):
        return (tables.contribution(),)


@dataclass(frozen=True)
class Context:
    project_id: str | None = None
    review_project_id: str | None = None


class FakeSignoffs:
    """The Signoff a post is made from: the stored row and the detail the dashboard would show."""

    def __init__(self, row, detail):
        self.row, self.detail = row, detail

    def _row(self, context, signoff_id, uow):
        return self.row

    def _dto(self, row, uow):
        return dict(self.detail)


class RecordingService:
    """A stand-in Signoff service that only records the decision call a stored intent makes."""

    def __init__(self):
        self.calls = []

    def review(self, ctx, signoff_id, **kwargs):
        self.calls.append(("review", signoff_id, kwargs))
        return NS(status="ok", error=None)

    def respond(self, ctx, signoff_id, **kwargs):
        self.calls.append(("respond", signoff_id, kwargs))
        return NS(status="ok", error=None)


class FakeApi:
    """A stand-in provider: what the bridge sends, edits and answers, and the updates a test queued."""

    def __init__(self):
        self.updates, self.sent, self.marked, self.answered, self.deleted = [], [], [], [], []

    def get_updates(self, offset, timeout, allowed_updates=()):
        return self.updates

    def send_message(self, chat_id, text, reply_to_message_id=None, message_thread_id=None, reply_markup=None,
                     disable_notification=False):
        self.sent.append({"chat_id": chat_id, "text": text, "thread": message_thread_id, "markup": reply_markup,
                          "silent": disable_notification})
        result = {"message_id": 700 + len(self.sent), "chat": {"id": chat_id}}
        if message_thread_id is not None:
            result.update(message_thread_id=message_thread_id, is_topic_message=True)
        return result

    def edit_message_reply_markup(self, chat_id, message_id, reply_markup):
        self.marked.append((chat_id, message_id, reply_markup))
        return True

    def answer_callback_query(self, callback_query_id, text=None):
        self.answered.append((callback_query_id, text))
        return True

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True


def approval_dto(*, category="internal_change", title="Restart the worker", preview=None, **extra):
    """The detail of one prepared change, as the Signoff post renders it."""
    return {"category": category, "title": title, "project_name": "Global", "proposer_display_name": "Ordubashy",
            "preview": preview if preview is not None else {"rationale": "It stopped.", "effects": ["It starts again."]},
            "attention": {"reason": "The worker is down."}, **extra}


def question_dto(form, *, title=None):
    """The detail of one input request, which the post renders from its form."""
    return {"category": "input_request", "title": title or form["title"], "project_name": "Global",
            "proposer_display_name": "Ordubashy", "input": form, "preview": {"input": form}}


def choice_form(*, kind="question", notes_required=False):
    """A single-choice questionnaire with exactly the Yes/No choices: a binary question."""
    return validate_form({"kind": kind, "title": "Deploy now?", "explanation": "The release is ready.",
                          "selection_mode": "single", "notes_required": notes_required,
                          "choices": [{"id": "yes", "label": "Yes", "explanation": "Deploy it."},
                                      {"id": "no", "label": "No", "explanation": "Wait."}]})


class PostTextTests(unittest.TestCase):
    """What the post says and which keyboard it carries, without a store."""

    def setUp(self):
        self.bridge = object.__new__(SignoffBridge)
        self.post = {"id": CARD_ID, "proposal_revision": 2, "payload_hash": "a" * 64, "expected_status_revision": 3}

    def test_an_approval_post_gets_approve_and_reject(self):
        text, buttons = self.bridge.compose(approval_dto(), "action", "https://example.test/signoffs")
        self.assertTrue(buttons)
        self.assertIn(CARD_HELP["action"], text)
        markup = keyboard({**self.post, "input_form": "action"})
        self.assertEqual([[button["text"] for button in row] for row in markup["inline_keyboard"]], [["Approve", "Reject"]])
        approve, reject = markup["inline_keyboard"][0]
        expected_tag = tag(self.post)
        self.assertEqual(approve["callback_data"], f"s1:{CARD_ID}:a:{expected_tag}")
        self.assertEqual(reject["callback_data"], f"s1:{CARD_ID}:r:{expected_tag}")
        self.assertRegex(expected_tag, r"^[0-9a-f]{12}$")

    def test_preference_card_shows_marked_lines_from_each_hunk(self):
        diff = "--- a\n+++ a\n@@ -1,2 +1,2 @@\n-old one\n+new one\n same\n@@ -7 +7 @@\n-old seven\n+new seven"
        preview = {"effects": [], "changes": [{"kind": "text", "resource": {"resource_type": "preference", "label": "All agents"},
                                                  "before": "old one\nsame\nother\nold seven", "after": "new one\nsame\nother\nnew seven", "diff": diff}]}
        text, buttons = self.bridge.compose(approval_dto(preview=preview, operation_name="preference_set"), "action", "https://example.test/signoffs")
        self.assertTrue(buttons)
        for line in ("  - old one", "  + new one", "    same", "  - old seven", "  + new seven"):
            self.assertIn(line, text)
        self.assertNotIn("@@", text)
        preview["changes"][0].update(before="", after="new one", diff="--- a\n+++ a\n@@ -0,0 +1 @@\n+new one")
        text, _ = self.bridge.compose(approval_dto(preview=preview, operation_name="preference_set"), "action", "https://example.test/signoffs")
        self.assertIn("  + new one", text)

    def test_a_send_time_is_shown_in_the_owner_s_timezone(self):
        with patch("qorqut_operations.local_time.current_timezone", lambda: "America/New_York"):
            text, buttons = self.bridge.compose(approval_dto(preview={"effects": [], "not_before": "2026-12-22T14:00:00.000000Z"}),
                                                "action", "https://example.test/signoffs")
        self.assertTrue(buttons)
        self.assertIn("Goes out Tue 2026-12-22 09:00 EST, also if you approve it earlier.", text)

    def test_a_yes_no_question_gets_yes_and_no(self):
        form = choice_form()
        text, buttons = self.bridge.compose(question_dto(form), "binary_input", "https://example.test/signoffs")
        self.assertTrue(buttons)
        self.assertIn(CARD_HELP["binary_input"], text)
        markup = keyboard({**self.post, "input_form": "binary_input"})
        self.assertEqual([[button["text"] for button in row] for row in markup["inline_keyboard"]], [["Yes", "No"]])
        self.assertEqual([button["callback_data"].split(":")[2] for button in markup["inline_keyboard"][0]], ["y", "n"])

    def test_the_button_data_fits_telegram_s_limit(self):
        for form in ("action", "binary_input"):
            for button in keyboard({**self.post, "input_form": form})["inline_keyboard"][0]:
                self.assertLessEqual(len(button["callback_data"].encode()), 64, form)

    def test_a_written_answer_post_has_no_buttons(self):
        form = validate_form({"kind": "question", "title": "Which room?", "explanation": "Tell me where.",
                              "selection_mode": "none"})
        text, buttons = self.bridge.compose(question_dto(form), "input", "https://example.test/signoffs")
        self.assertFalse(buttons)
        self.assertIn(HELP["input"], text)

    def test_a_status_notice_has_no_buttons(self):
        self.assertIsNone(keyboard({**self.post, "input_form": "status"}))

    def test_a_truncated_post_has_no_buttons_and_keeps_today_s_help(self):
        # A cut proposal is approved in the app only: the owner approves only what he has seen.
        text, buttons = self.bridge.compose(approval_dto(preview={"effects": ["y" * 200] * 30}), "action",
                                            "https://example.test/signoffs")
        self.assertFalse(buttons)
        self.assertIn("Truncated: the complete text is in the Signoffs view", text)
        self.assertIn(HELP["action"], text)
        self.assertNotIn(CARD_HELP["action"], text)

    def test_an_edited_text_shows_what_goes_and_what_comes(self):
        change = {"kind": "text", "resource": {"label": "Calendar"}, "before": "Keep.\nOne line.\n", "after": "Keep.\nTwo lines.\n",
                  "diff": "--- a\n+++ a\n@@ -1,2 +1,2 @@\n Keep.\n-One line.\n+Two lines."}
        text, buttons = self.bridge.compose(approval_dto(preview={"changes": [change]}), "action", "https://example.test/signoffs")
        self.assertTrue(buttons)
        self.assertIn("- Calendar:\n    Keep.\n  - One line.\n  + Two lines.", text)
        change["diff"] += "\n+more" * 12
        self.assertFalse(self.bridge.compose(approval_dto(preview={"changes": [change]}), "action", "https://example.test/signoffs")[1])

    def test_the_change_comes_first_then_the_reason_and_the_facts_in_the_owner_s_zone(self):
        self.bridge.bridge = NS(now=lambda: NOW)
        self.addCleanup(local_time.set_owner_timezone, None)
        local_time.set_owner_timezone("America/New_York")
        preview = {"rationale": "They asked.", "facts": [
                       {"label": "Recipient", "text": "Dana Fields · dana@example.net"},
                       {"label": "They wrote", "text": "Does Friday work?", "at": "2026-11-01T06:00:00Z"},
                       {"label": "Answers", "text": "Dana: Hello", "at": "2026-11-01T06:00:00Z"}],
                   "changes": [{"kind": "structured", "resource": {"label": "Mail"},
                                "fields": [{"path": "send_at", "after": "2026-11-01T15:00:00Z"}]}]}
        text, buttons = self.bridge.compose(approval_dto(preview=preview), "action", "https://example.test/signoffs")
        self.assertTrue(buttons)
        self.assertIn("- Mail send_at: 2026-11-01 10:00 EST\n\nReason: They asked.\nRecipient: Dana Fields · dana@example.net\n"
                      "Answers: Dana: Hello · 3 hours ago, 2026-11-01 01:00 EST\n", text)
        self.assertNotIn("Does Friday work?", text)  # what was written before is opened on the dashboard's card

    def test_a_browser_action_post_has_no_buttons_and_points_to_the_app(self):
        form = validate_form({"kind": "browser_action", "title": "Sign in to the portal", "explanation": "Sign in there.",
                              "tab": TAB, "selection_mode": "none"})
        text, buttons = self.bridge.compose(question_dto(form), "input", "https://example.test/signoffs")
        self.assertFalse(buttons)
        self.assertIn(BROWSER_ACTION_HELP, text)
        self.assertIn("Open the Signoffs view: https://example.test/signoffs", text)

    def test_a_reaction_on_a_browser_action_points_to_the_app(self):
        form = validate_form({"kind": "browser_action", "title": "Sign in to the portal", "explanation": "Sign in there.",
                              "tab": TAB, "selection_mode": "none"})
        bridge = object.__new__(SignoffBridge)
        bridge.bridge = NS(config=NS(chat=lambda _: {}))
        bridge.post_of = lambda uow, **where: {"input_form": "input", "state": "active", "signoff_id": "example",
                                              "proposal_revision": 1, "payload_hash": "hash", "expected_status_revision": 1,
                                              "decision_json": None}
        bridge.signoff = lambda uow, signoff_id: {"id": "example", "category": "input_request", "state": "pending",
                                                  "superseded_by_id": None, "proposal_revision": 1, "payload_hash": "hash",
                                                  "status_revision": 1, "preview_json": {"input": form}}
        bridge._record_link = lambda uow, row: "https://example.test/signoffs"
        bridge._notice = lambda uow, update_id, code, text: setattr(bridge, "notice", text)
        with patch("qorqut_telegram.signoffs.store.message_by_provider", return_value={"id": "post"}), \
             patch("qorqut_telegram.signoffs.store.in_destination", return_value=True):
            result = bridge.route_reaction(None, {"new": ["👍"], "old": [], "chat_id": 1, "message_id": 2, "update_id": 3}, NOW)
        self.assertEqual(result[:2], ("ignored", "reaction_not_supported"))
        self.assertEqual(bridge.notice, BROWSER_ACTION_HELP + " https://example.test/signoffs")

    def message_card(self, **fields):
        preview = {"changes": [{"kind": "structured", "resource": {"label": "Personal WhatsApp"},
                                "fields": [{"path": path, "after": after} for path, after in fields.items()]}]}
        return self.bridge.compose(approval_dto(preview=preview), "action", "https://example.test/signoffs")

    def test_a_personal_message_shows_its_recipient_and_all_its_words(self):
        words = "word " * 180 + "end"
        text, buttons = self.message_card(chat_id="1555@s.whatsapp.net", chat_name="Dana Fields", text=words)
        self.assertTrue(buttons)
        self.assertIn("chat_name: Dana Fields", text)
        self.assertIn(words, text)
        text, buttons = self.message_card(chat_name="Dana Fields", text=words * 2)
        self.assertFalse(buttons)  # not shown whole, so it is decided in the app
        self.assertIn("- Personal WhatsApp text: word", text)

    def test_a_file_card_with_a_warning_keeps_its_caption_and_leaves_out_the_picture_data(self):
        text, buttons = self.message_card(
            send_warning="An identical message may already have been sent.", chat_id="1555@s.whatsapp.net", chat_name="Dana Fields",
            file_name="plan.pdf", file_kind="document", file_mime="application/pdf", file_size=120, file_sha256="a" * 64,
            caption="The plan we discussed", thumbnail="QUJD" * 2000)
        self.assertTrue(buttons)
        self.assertIn("caption: The plan we discussed", text)
        self.assertNotIn("QUJD", text)


class Fixture(unittest.TestCase):
    """A real store, the pinned bridge and a stand-in provider; the settings the owner's own chat and a forum group give."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.database = Database(self.root / "operations.sqlite",
                                 assembly=host_assembly(ChangeFeed(), ExtensionSet((ContractTelegram(),)))).initialize_target()
        self.addCleanup(self.database.close)
        self.owner, self.installation = new_id(), new_id()
        self.sequence = 0
        with self.database.transaction() as uow:
            for identity, kind in ((self.owner, "human"), (AGENT, "agent")):
                uow.repository("principals").insert({"id": identity, "kind": kind, "display_name": kind})
            uow.repository("installation").insert({"id": "service", "installation_id": self.installation,
                                                   "owner_principal_id": self.owner, "management_coordinator_id": AGENT})
        self.bridge = TelegramBridge(
            NS(database=self.database, application=NS(writer_admission=None,
                                                      ensure_writes_open=Application.ensure_writes_open)),
            state_dir=self.root, clock=lambda: store.parse(NOW))
        self.use(self.shared_config())
        self.api = self.bridge.api = FakeApi()

    # ----- layout -------------------------------------------------------------------------------------------------

    def shared_config(self):
        return TelegramConfig(enabled=True, bot_id=10, installation_id=self.installation, owner_principal_id=self.owner,
                              owner_telegram_user_id=OWNER_USER, activation_at=PAST, dashboard_origin="http://qorqut.test:1071",
                              chats=(ChatBinding("ordubashy", OWNER_USER, "private", AGENT),
                                     ChatBinding("signoffs", OWNER_USER, "private"),
                                     ChatBinding("urgent", OWNER_USER, "private")))

    def forum_config(self):
        return TelegramConfig(enabled=True, bot_id=10, installation_id=self.installation, owner_principal_id=self.owner,
                              owner_telegram_user_id=OWNER_USER, activation_at=PAST, dashboard_origin="http://qorqut.test:1071",
                              chats=(ChatBinding("ordubashy", GROUP, "supergroup", AGENT, 1001),
                                     ChatBinding("signoffs", GROUP, "supergroup", None, 1002),
                                     ChatBinding("urgent", GROUP, "supergroup", None, 1003)))

    def use(self, config):
        with self.database.transaction() as uow:
            store.ensure_state(uow, config, {"installation_id": self.installation, "owner_principal_id": self.owner}, now=PAST)
            state = store.get_state(uow)
        self.config = config
        self.bridge.config = config
        self.bridge.current_config = lambda: config
        self.binding = {"generation": state["config_generation"], "fingerprint": config.binding_fingerprint(),
                        "owner": self.owner, "installation": self.installation}
        self.bridge.check_binding = lambda uow: dict(self.binding)

    # ----- rows ---------------------------------------------------------------------------------------------------

    def read(self, sql, *args):
        with self.database.read() as uow:
            return [dict(row) for row in uow.connection.execute(sql, args)]

    def insert_signoff(self, *, revision=1, payload_hash="a" * 64, status_revision=1, state="pending",
                       category="internal_change", superseded=None, preview=None):
        with self.database.transaction() as uow:
            identity = new_id()
            self.sequence += 1
            uow.connection.execute(
                "INSERT INTO signoffs (id, review_project_id, review_scope_kind, proposer_principal_id, operation_name, "
                "operation_version, proposal_revision, payload_hash, change_set, preview_json, expected_targets_json, "
                "policy_binding_json, affected_scope_json, state, status_revision, superseded_by_id, updated_sequence, "
                "created_at, updated_at, category) VALUES (?, NULL, 'global', ?, 'telegram_send', 1, ?, ?, x'00', ?, '{}', '{}', "
                "'{}', ?, ?, ?, ?, ?, ?, ?)",
                (identity, AGENT, revision, payload_hash, json.dumps(preview or {}, sort_keys=True), state, status_revision,
                 superseded, self.sequence, NOW, NOW, category))
            return dict(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (identity,)).fetchone())

    def card(self, *, provider=900, category="internal_change", form="action", revision=1, payload_hash="a" * 64,
             status_revision=1, state="pending", superseded=None, preview=None, frozen=None):
        """A stored bot post of the Signoffs destination, its frozen binding, and the Signoff it was posted for.

        ``frozen`` overrides the binding the post froze, which is how a card left behind by a changed proposal is made.
        """
        signoff = self.insert_signoff(revision=revision, payload_hash=payload_hash, status_revision=status_revision,
                                      state=state, category=category, superseded=superseded, preview=preview)
        post_revision, post_hash, post_status = frozen or (revision, payload_hash, status_revision)
        with self.database.transaction() as uow:
            message = store.insert_message(uow, direction="outbound", chat=self.config.chat("signoffs"),
                                           purpose="signoff_post", body="A Signoff post", now=PAST,
                                           telegram_message_id=provider)
            row = uow.repository("telegram_signoff_posts").insert({
                "id": new_id(), "signoff_id": signoff["id"], "generation": 1, "category": category,
                "proposal_revision": post_revision, "payload_hash": post_hash,
                "expected_status_revision": post_status, "input_form": form, "state": "active",
                "message_id": message["id"], "activation_at": PAST, "created_at": PAST, "updated_at": PAST})
        return {"signoff": signoff, "message": message, "post": store.decode(row)}

    def post(self, card):
        return store.decode(self.read("SELECT * FROM telegram_signoff_posts WHERE id=?", card["post"]["id"])[0])

    # ----- updates ------------------------------------------------------------------------------------------------

    def raw_callback(self, update_id, chat_id, message_id, data, *, actor_id=OWNER_USER, is_bot=False, user=True,
                     chat_type="private", thread=None):
        message = {"message_id": message_id, "date": int(store.parse(PAST).timestamp()),
                   "chat": {"id": chat_id, "type": chat_type}}
        if thread is not None:
            message.update(message_thread_id=thread, is_topic_message=True)
        query = {"id": f"cb-{update_id}", "chat_instance": "chat-instance", "data": data, "message": message}
        if user:
            query["from"] = {"id": actor_id, "is_bot": is_bot}
        return {"update_id": update_id, "callback_query": query}

    def press(self, update_id, card, letter="a", *, tag_value=None, **options):
        """One raw update: a button press on the card, by the owner unless a test says otherwise."""
        chat = self.config.chat("signoffs")
        data = f"s1:{card['post']['id']}:{letter}:{tag_value or tag(card['post'])}"
        return self.raw_callback(update_id, chat.chat_id, card["message"]["telegram_message_id"], data,
                                 chat_type=chat.chat_type, thread=chat.message_thread_id, **options)

    def raw_reaction(self, update_id, card, emoji="👍"):
        chat = self.config.chat("signoffs")
        return {"update_id": update_id, "message_reaction": {
            "chat": {"id": chat.chat_id, "type": chat.chat_type},
            "message_id": card["message"]["telegram_message_id"], "user": {"id": OWNER_USER, "is_bot": False},
            "date": int(store.parse(NOW).timestamp()), "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": emoji}]}}

    def run_updates(self, *updates):
        self.api.updates = list(updates)
        self.assertEqual(poll_once(self.bridge), 0.0)
        self.api.updates = []

    def outcome(self, update_id):
        row, = self.read("SELECT state, reason FROM telegram_updates WHERE update_id=?", update_id)
        return row["state"], row["reason"]

    def answered(self):
        return list(self.api.answered)

    def notices(self):
        return [row["body"] for row in self.read("SELECT body FROM telegram_messages WHERE purpose='notice' ORDER BY rowid")]


class StatusNoticeTests(Fixture):
    def test_what_was_not_carried_out_is_told_apart_with_its_reason_and_told_once(self):
        cases = {"This is outdated and was not carried out: The task changed": ("conflicted", {"message": "The task changed"}, None),
                 "This was approved but failed: Refused": ("applied", None, {"state": "failed", "error": {"message": "Refused"}}),
                 "This was approved, but it is not confirmed whether it was carried out: No answer":
                     ("applied", None, {"state": "reconciliation_required", "error": {"message": "No answer"}})}
        for provider, (state, error, execution) in enumerate(cases.values(), 900):
            card = self.card(provider=provider, state=state)
            with self.database.transaction() as uow:
                uow.connection.execute("UPDATE signoffs SET error_json=?, execution_json=? WHERE id=?", (
                    json.dumps(error) if error else None, json.dumps(execution or {}), card["signoff"]["id"]))
        self.card(provider=950, state="applied")
        self.bridge.runtime.signoffs = FakeSignoffs(None, approval_dto(review_project_id=None))
        for expected in (True, False):
            with self.database.transaction() as uow:
                self.assertEqual(self.bridge.signoff_bridge._status_notices(uow, store.get_state(uow), NOW), expected)
        said = [row["body"] for row in self.read("SELECT body FROM telegram_messages WHERE body LIKE 'Status:%'")]
        self.assertEqual(len(said), len(cases))
        for text in cases:
            self.assertEqual(sum(text in body for body in said), 1, text)


class PressTests(Fixture):
    """What a press decides, what it refuses, and what the owner is told."""

    def test_the_owner_presses_approve_and_the_same_intent_a_reaction_records_is_stored(self):
        card = self.card()
        self.run_updates(self.press(1, card, "a"))
        stored = self.post(card)
        self.assertEqual((stored["decision_json"]["kind"], stored["decision_json"]["decision"]), ("button", "approve"))
        self.assertEqual(stored["decision_json"]["binding"], self.binding)
        self.assertEqual(stored["decision_json"]["state"], "pending")
        self.assertEqual(self.answered(), [("cb-1", "Approved.")])
        self.assertEqual(self.outcome(1), ("done", None))
        # The press is stored as its own update kind, with the card it names (it has no date of its own).
        update, = self.read("SELECT * FROM telegram_updates WHERE update_id=1")
        self.assertEqual((update["kind"], update["chat_id"], update["message_id"], update["actor_id"], update["sent_at"]),
                         ("callback_query", OWNER_USER, 900, OWNER_USER, None))

    def test_a_press_records_the_intent_a_reaction_records(self):
        reacted, pressed = self.card(provider=900), self.card(provider=901)
        self.run_updates(self.raw_reaction(1, reacted))
        self.run_updates(self.press(2, pressed, "a"))
        reaction, button = self.post(reacted)["decision_json"], self.post(pressed)["decision_json"]
        self.assertEqual(set(button), set(reaction))
        self.assertEqual((reaction["kind"], reaction["decision"], button["kind"], button["decision"]),
                         ("reaction", "approve", "button", "approve"))
        self.assertEqual((button["feedback"], button["state"], button["attempts"]), (None, "pending", 0))

    def test_the_owner_presses_reject_and_the_reason_is_the_reaction_note(self):
        card = self.card()
        self.run_updates(self.press(1, card, "r"))
        self.assertEqual(self.post(card)["decision_json"]["feedback"], "Owner rejected in Telegram")
        self.assertEqual(self.answered(), [("cb-1", "Rejected.")])

    def test_a_reject_after_a_written_reply_uses_that_reply_as_the_reason(self):
        card = self.card()
        with self.database.transaction() as uow:
            uow.connection.execute("INSERT INTO signoff_notes(id,signoff_id,body,created_by,created_at,refs_json) "
                                   "VALUES(?,?,?,?,?,'[]')", (new_id(), card["signoff"]["id"], "Not this week.", self.owner, NOW))
        self.run_updates(self.press(1, card, "r"))
        self.assertIsNone(self.post(card)["decision_json"]["feedback"])

    def test_a_yes_no_press_answers_the_question(self):
        card = self.card(form="binary_input", category="input_request",
                         preview={"input": choice_form()})
        self.run_updates(self.press(1, card, "n"))
        self.assertEqual(self.post(card)["decision_json"]["decision"], "no")
        self.assertEqual(self.answered(), [("cb-1", "Answered.")])

    def test_a_second_press_says_already_and_changes_nothing(self):
        card = self.card()
        self.run_updates(self.press(1, card, "a"))
        decided = self.post(card)["decision_json"]
        self.run_updates(self.press(2, card, "a"))
        self.run_updates(self.press(3, card, "r"))
        self.assertEqual(self.post(card)["decision_json"], decided)
        self.assertEqual(self.answered(), [("cb-1", "Approved."), ("cb-2", "Already approved."),
                                           ("cb-3", "Already decided.")])

    def test_a_stale_proposal_refuses_the_press_and_drops_the_buttons(self):
        card = self.card(revision=2, frozen=(1, "b" * 64, 1))
        self.run_updates(self.press(1, card, "a"))
        self.assertEqual(self.answered(), [("cb-1", OUT_OF_DATE)])
        self.assertIsNone(self.post(card)["decision_json"])
        edit, = self.read("SELECT * FROM telegram_outbox WHERE source_kind='signoff_buttons'")
        self.assertEqual((edit["kind"], edit["message_id"], edit["chat_name"]), ("edit", card["message"]["id"], "signoffs"))
        payload = json.loads(edit["payload_json"])
        self.assertTrue(payload["clear_markup"])
        self.assertNotIn("text", payload)
        # The removal rides the ordinary outbox: no provider call happened while the press was being routed.
        self.assertEqual(self.api.marked, [])
        self.assertTrue(self.bridge.dispatcher.dispatch_one(uploads=False))
        self.assertEqual(self.api.marked, [(OWNER_USER, 900, {"inline_keyboard": []})])

    def test_a_button_data_that_does_not_match_refuses_the_press_and_drops_the_buttons(self):
        wrong_tag, wrong_post = self.card(provider=900), self.card(provider=901)
        self.run_updates(self.press(1, wrong_tag, "a", tag_value="0" * 12))
        self.run_updates(self.raw_callback(2, OWNER_USER, 901, f"s1:{new_id()}:a:{tag(wrong_post['post'])}"))
        self.assertEqual([text for _query, text in self.answered()], [OUT_OF_DATE, OUT_OF_DATE])
        self.assertIsNone(self.post(wrong_tag)["decision_json"])
        self.assertIsNone(self.post(wrong_post)["decision_json"])
        self.assertEqual(len(self.read("SELECT * FROM telegram_outbox WHERE source_kind='signoff_buttons'")), 2)

    def test_a_message_that_is_not_our_current_card_is_refused(self):
        card = self.card(provider=900)
        status = self.card(provider=901, form="status")
        with self.database.transaction() as uow:
            store.insert_message(uow, direction="outbound", chat=self.config.chat("signoffs"), purpose="notice",
                                 body="A notice", now=PAST, telegram_message_id=952)
        cases = {
            "unknown message": self.raw_callback(1, OWNER_USER, 950, f"s1:{CARD_ID}:a:{tag(card['post'])}"),
            "status notice": self.press(2, status),
            "a bot message that is not a card": self.raw_callback(3, OWNER_USER, 952, f"s1:{CARD_ID}:a:{tag(card['post'])}"),
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                self.run_updates(raw)
        self.assertEqual([text for _query, text in self.answered()], [NOT_CURRENT, NOT_CURRENT, NOT_CURRENT])
        self.assertIsNone(self.post(card)["decision_json"])

    def test_a_card_in_another_topic_is_refused(self):
        self.use(self.forum_config())
        card = self.card(provider=900)
        with self.database.transaction() as uow:
            store.insert_message(uow, direction="outbound", chat=self.config.chat("ordubashy"),
                                 purpose="notice", body="In Ordubashy's topic", now=PAST, telegram_message_id=953)
        self.run_updates(self.raw_callback(1, GROUP, 953, f"s1:{CARD_ID}:a:{tag(card['post'])}", chat_type="supergroup",
                                          thread=1001))
        self.assertEqual(self.answered(), [("cb-1", NOT_CURRENT)])
        self.assertIsNone(self.post(card)["decision_json"])

    def test_only_the_owner_can_press(self):
        card = self.card()
        presses = {
            "another person": self.press(1, card, "a", actor_id=STRANGER),
            "a bot": self.press(2, card, "a", is_bot=True),
            "no user": self.press(3, card, "a", user=False),
        }
        for name, raw in presses.items():
            with self.subTest(name=name):
                self.run_updates(raw)
        self.assertEqual([text for _query, text in self.answered()], [ONLY_OWNER, ONLY_OWNER, ONLY_OWNER])
        self.assertIsNone(self.post(card)["decision_json"])

    def test_a_card_decided_in_the_app_is_refused(self):
        card = self.card(state="approved")
        self.run_updates(self.press(1, card, "a"))
        self.assertEqual(self.answered(), [("cb-1", OUT_OF_DATE)])
        self.assertIsNone(self.post(card)["decision_json"])
        self.assertEqual(len(self.read("SELECT * FROM telegram_outbox WHERE source_kind='signoff_buttons'")), 1)

    def test_a_superseded_signoff_is_refused(self):
        replacement = self.insert_signoff()
        card = self.card(superseded=replacement["id"])
        self.run_updates(self.press(1, card, "a"))
        self.assertEqual(self.answered(), [("cb-1", OUT_OF_DATE)])
        self.assertIsNone(self.post(card)["decision_json"])

    def test_every_press_is_answered_exactly_once(self):
        card = self.card()
        self.run_updates(self.press(1, card, "a"))
        self.run_updates(self.press(2, card, "a"))
        self.run_updates(self.press(3, card, "a", actor_id=STRANGER))
        self.assertEqual([query for query, _text in self.answered()], ["cb-1", "cb-2", "cb-3"])

    def test_a_press_that_errors_is_answered_once_when_it_stops_retrying(self):
        card = self.card()
        with patch.object(self.bridge.signoff_bridge, "route_callback", side_effect=DomainError("storage_error", "boom")):
            self.run_updates(self.press(1, card, "a"))
        self.assertEqual(self.answered(), [("cb-1", NOT_CURRENT)])
        self.assertEqual(self.outcome(1), ("failed", "storage_error"))
        self.assertIsNone(self.post(card)["decision_json"])

    def test_a_press_that_cannot_be_processed_yet_is_answered_when_it_is(self):
        card = self.card()
        with patch.object(self.bridge.signoff_bridge, "route_callback", side_effect=DomainError("maintenance", "closed")):
            self.api.updates = [self.press(1, card, "a")]
            with self.assertRaises(DomainError) as raised:
                poll_once(self.bridge)
        self.assertEqual(raised.exception.code, "maintenance")
        self.assertEqual(self.answered(), [])
        self.assertEqual(self.outcome(1), ("received", None))
        # The next pass processes the kept update, answers it once, and only then is it a decision.
        self.assertEqual(poll_once(self.bridge), 0.0)
        self.assertEqual(self.answered(), [("cb-1", "Approved.")])
        self.assertEqual(self.post(card)["decision_json"]["kind"], "button")

    def test_a_reaction_on_the_same_card_still_decides_and_is_never_answered(self):
        card = self.card()
        self.run_updates(self.raw_reaction(1, card))
        self.assertEqual(self.post(card)["decision_json"]["kind"], "reaction")
        self.assertEqual(self.answered(), [])

    def test_the_forum_topic_layout_works_the_same(self):
        self.use(self.forum_config())
        card = self.card()
        self.assertEqual(card["message"]["message_thread_id"], 1002)
        self.run_updates(self.press(1, card))
        self.assertEqual(self.answered(), [("cb-1", "Approved.")])
        self.assertEqual(self.post(card)["decision_json"]["kind"], "button")

    def test_a_stale_button_intent_tells_him_the_tap_was_not_applied(self):
        # The execution notice names how he decided: a tap on the card, not the reaction the tap stands for.
        for card, kind, update_id in ((self.card(provider=900), "button", 7), (self.card(provider=901), "reaction", 8)):
            intent = {"kind": kind, "decision": "approve", "feedback": None, "update_id": update_id, "at": NOW,
                      "state": "pending", "attempts": 0, "binding": self.binding}
            with self.database.transaction() as uow:
                uow.repository("telegram_signoff_posts").update(card["post"]["id"], {"decision_json": intent},
                                                                expected_revision=card["post"]["revision"])
            self.bridge.signoff_bridge._finish(card["post"], "stale", "stale_binding", NOW)
        tapped, = [body for body in self.notices() if "your tap" in body]
        self.assertIn("That Signoff changed before your tap was applied, so nothing was decided", tapped)
        reacted, = [body for body in self.notices() if "your reaction" in body]
        self.assertIn("That Signoff changed before your reaction was applied, so nothing was decided", reacted)


class SendingTests(Fixture):
    """The card as it goes out: one row of two buttons, and none where the owner may not decide with a button."""

    def create_post(self, *, preview=None, category="internal_change", detail=None):
        signoff = self.insert_signoff(category=category,
                                      preview={"input": detail["input"]} if detail and detail.get("input") else None)
        with self.database.read() as uow:
            row = self.bridge.signoff_bridge.signoff(uow, signoff["id"])
        self.bridge.runtime.signoffs = FakeSignoffs(row, detail or approval_dto(preview=preview))
        item = {"id": signoff["id"], "review_project_id": None, "project_name": None, "project_slug": None,
                "proposal_revision": signoff["proposal_revision"], "payload_hash": signoff["payload_hash"],
                "status_revision": signoff["status_revision"]}
        with self.database.transaction() as uow:
            self.assertTrue(self.bridge.signoff_bridge._create_post(uow, Context(), {"id": new_id()}, item,
                                                                    store.get_state(uow), NOW))
        return self.read("SELECT * FROM telegram_signoff_posts ORDER BY rowid DESC LIMIT 1")[0]

    def test_a_post_goes_out_with_its_two_buttons(self):
        post = self.create_post()
        self.assertTrue(self.bridge.dispatcher.dispatch_one(uploads=False))
        sent, = self.api.sent
        self.assertIsNone(sent["thread"])
        self.assertEqual(sent["markup"], keyboard(post))
        self.assertIn(CARD_HELP["action"], sent["text"])

    def test_a_forum_topic_post_goes_out_with_its_buttons_in_its_topic(self):
        self.use(self.forum_config())
        post = self.create_post()
        self.assertTrue(self.bridge.dispatcher.dispatch_one(uploads=False))
        sent, = self.api.sent
        self.assertEqual(sent["thread"], 1002)
        self.assertEqual(sent["markup"], keyboard(post))

    def test_a_truncated_post_goes_out_without_buttons(self):
        post = self.create_post(preview={"effects": ["y" * 200] * 30})
        self.assertEqual(post["input_form"], "action")
        self.assertTrue(self.bridge.dispatcher.dispatch_one(uploads=False))
        self.assertIsNone(self.api.sent[0]["markup"])
        self.assertIn("Truncated:", self.api.sent[0]["text"])

    def test_a_written_answer_post_goes_out_without_buttons(self):
        form = validate_form({"kind": "question", "title": "Which room?", "explanation": "Tell me where.",
                              "selection_mode": "none"})
        post = self.create_post(category="input_request", detail=question_dto(form))
        self.assertEqual(post["input_form"], "input")
        self.assertTrue(self.bridge.dispatcher.dispatch_one(uploads=False))
        self.assertIsNone(self.api.sent[0]["markup"])
        self.assertIn(HELP["input"], self.api.sent[0]["text"])

    def test_a_browser_action_post_goes_out_without_buttons(self):
        form = validate_form({"kind": "browser_action", "title": "Sign in to the portal", "explanation": "Sign in there.",
                              "tab": TAB, "selection_mode": "none"})
        post = self.create_post(category="input_request", detail=question_dto(form))
        self.assertEqual(post["input_form"], "input")
        self.assertTrue(self.bridge.dispatcher.dispatch_one(uploads=False))
        self.assertIsNone(self.api.sent[0]["markup"])
        self.assertIn(BROWSER_ACTION_HELP, self.api.sent[0]["text"])


class RenotifyTests(Fixture):
    """A Signoff the owner was already told about on Telegram does not notify him again while it is the same proposal."""

    create_post = SendingTests.create_post

    def send_all(self):
        while self.bridge.dispatcher.dispatch_one(uploads=False):
            pass

    def retire_last(self, reason):
        post = store.decode(self.read("SELECT * FROM telegram_signoff_posts ORDER BY rowid DESC LIMIT 1")[0])
        with self.database.transaction() as uow:
            self.bridge.signoff_bridge.retire(uow, post, reason, NOW)

    def test_the_first_post_notifies(self):
        self.create_post()
        self.send_all()
        self.assertFalse(self.api.sent[0]["silent"])

    def test_the_same_proposal_posted_again_is_silent(self):
        self.create_post()
        self.send_all()
        for reason in ("refreshed", "notify_cleared"):
            with self.subTest(reason=reason):
                self.retire_last(reason)
                with self.database.read() as uow:
                    row = dict(self.bridge.signoff_bridge.signoff(uow, self.bridge.runtime.signoffs.row["id"]))
                item = {"id": row["id"], "review_project_id": None, "project_name": None, "project_slug": None,
                        "proposal_revision": row["proposal_revision"], "payload_hash": row["payload_hash"],
                        "status_revision": row["status_revision"]}
                with self.database.transaction() as uow:
                    self.assertTrue(self.bridge.signoff_bridge._create_post(uow, Context(), {"id": new_id()}, item,
                                                                            store.get_state(uow), NOW))
                self.send_all()
                self.assertTrue(self.api.sent[-1]["silent"])

    def test_a_snoozed_card_comes_back_with_a_sound(self):
        post = self.create_post()
        self.send_all()
        self.retire_last("snoozed")
        with self.database.transaction() as uow:
            uow.connection.execute("DELETE FROM telegram_signoff_posts WHERE id!=?", (post["id"],))
        signoff_id = post["signoff_id"]
        with self.database.read() as uow:
            row = dict(self.bridge.signoff_bridge.signoff(uow, signoff_id))
        item = {"id": row["id"], "review_project_id": None, "project_name": None, "project_slug": None,
                "proposal_revision": row["proposal_revision"], "payload_hash": row["payload_hash"],
                "status_revision": row["status_revision"]}
        with self.database.transaction() as uow:
            self.bridge.signoff_bridge._create_post(uow, Context(), {"id": new_id()}, item, store.get_state(uow), NOW)
        self.send_all()
        self.assertFalse(self.api.sent[-1]["silent"])

    def test_a_new_delivery_of_the_same_proposal_keeps_the_card(self):
        post = store.decode(self.create_post())
        self.send_all()
        post = store.decode(self.read("SELECT * FROM telegram_signoff_posts WHERE id=?", post["id"])[0])
        with self.database.read() as uow:
            row = dict(self.bridge.signoff_bridge.signoff(uow, post["signoff_id"]))
        item = {"id": row["id"], "proposal_revision": row["proposal_revision"], "payload_hash": row["payload_hash"],
                "status_revision": row["status_revision"]}
        newer = {"id": new_id()}
        bridge = self.bridge.signoff_bridge
        with self.database.transaction() as uow:
            self.assertIsNone(bridge._retire_reason(uow, post, {row["id"]: (newer, item)}, NOW, self.owner))
            self.assertTrue(bridge._follow_delivery(uow, post, newer))
        kept = self.read("SELECT state, notification_id FROM telegram_signoff_posts WHERE id=?", post["id"])[0]
        self.assertEqual(kept, {"state": "active", "notification_id": newer["id"]})
        self.assertEqual(len(self.api.sent), 1)

    def test_a_changed_proposal_still_replaces_the_card(self):
        post = store.decode(self.create_post())
        self.send_all()
        post = store.decode(self.read("SELECT * FROM telegram_signoff_posts WHERE id=?", post["id"])[0])
        item = {"id": post["signoff_id"], "proposal_revision": post["proposal_revision"] + 1,
                "payload_hash": post["payload_hash"], "status_revision": post["expected_status_revision"]}
        with self.database.read() as uow:
            self.assertEqual(self.bridge.signoff_bridge._retire_reason(
                uow, post, {post["signoff_id"]: ({"id": post["notification_id"]}, item)}, NOW, self.owner), "replaced")


class DecisionKeyTests(unittest.TestCase):
    """The button records through the reaction's execution path, with the same idempotency key."""

    def test_a_button_uses_the_key_and_call_a_reaction_uses(self):
        bridge = object.__new__(SignoffBridge)
        service = RecordingService()
        bridge.bridge = NS(runtime=NS(signoffs=service), application=NS())
        post = {"id": "post-1", "proposal_revision": 2, "payload_hash": "a" * 64, "expected_status_revision": 3}
        row = {"id": "signoff-1"}
        cases = (("reaction", "approve", ("review", "telegram:post-1:reaction")),
                 ("button", "approve", ("review", "telegram:post-1:reaction")),
                 ("button", "reject", ("review", "telegram:post-1:reaction")),
                 ("reaction", "yes", ("respond", "telegram:post-1:reaction")),
                 ("button", "no", ("respond", "telegram:post-1:reaction")))
        for kind, decision, expected in cases:
            with self.subTest(kind=kind, decision=decision):
                service.calls.clear()
                feedback = "Owner rejected in Telegram" if decision == "reject" else None
                bridge._call(post, {"kind": kind, "decision": decision, "feedback": feedback, "update_id": 7}, row, None, "")
                call, signoff_id, kwargs = service.calls[0]
                self.assertEqual((call, signoff_id, kwargs["idempotency_key"]), (expected[0], "signoff-1", expected[1]))
                self.assertEqual((kwargs["proposal_revision"], kwargs["payload_hash"], kwargs["expected_status_revision"]),
                                 (2, "a" * 64, 3))
                if expected[0] == "review":
                    self.assertEqual((kwargs["decision"], kwargs["feedback"]), (decision, feedback))
                else:
                    self.assertEqual(kwargs["selected_choices"], [decision])


if __name__ == "__main__":
    unittest.main()