"""An identical send is refused while the earlier one is uncertain, until the owner settles it.

A real store, bridge and operations with a stand-in provider; nothing here reaches Telegram.
"""
from contextlib import contextmanager
import hashlib
import io
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest

# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from qorqut_operations.contracts import DomainError
from qorqut_telegram import store
from qorqut_telegram.api import TelegramApiError
from qorqut_telegram.media_operations import TelegramFiles
from qorqut_telegram.operations import TelegramOperations
from qorqut_telegram.outbox import Dispatcher
import test_telegram_shared_dm as shared

DATA = b"invented report\n"


class Sources:
    """The one file the agent may send."""

    def __init__(self, agent):
        self.source = NS(kind="workspace", binding={"principal_id": agent}, filename="report.txt")

    def authorize(self, ctx, source, uow):
        return self.source

    recheck = authorize

    @contextmanager
    def open_source(self, authorized):
        yield NS(stream=io.BytesIO(DATA), assert_unchanged=lambda: None)


class UncertainRepeatTests(shared.SharedChatFixture):
    def setUp(self):
        super().setUp()
        runtime = NS(application=NS(current_context=lambda ctx, uow: ctx))
        self.operations = TelegramOperations(runtime, self.bridge)
        self.ctx = NS(principal_id=self.agent, principal_kind="agent", delegation_assignment_id=None,
                      project_id=None, review_project_id=None, agent_id=None)
        self.sent = []

    def send(self, text):
        args = {"text": text, "purpose": "update"}
        with self.database.transaction() as uow:
            return self.operations.apply_send(self.ctx, NS(arguments=args), uow)

    def dispatch(self, lost=False):
        def send_message(chat_id, text, *args, **kwargs):
            self.sent.append(text)
            if lost:
                raise TelegramApiError("timeout", "No answer")
            return {"message_id": 700 + len(self.sent), "chat": {"id": chat_id}}

        self.api.send_message = send_message
        Dispatcher(self.bridge).dispatch_one(uploads=False)

    def mark_delivered(self, message_id, provider_message_id):
        with self.database.transaction() as uow:
            outbox = store.outbox(uow, store.message(uow, message_id)["outbox_id"])
            args = {"outbox_id": outbox["id"], "expected_revision": outbox["revision"], "action": "mark_delivered",
                    "provider_message_id": provider_message_id}
            self.operations.apply_resolve(self.ctx, NS(arguments=args), uow)

    def assert_refused(self, call, message_id):
        before = self.read("SELECT id FROM telegram_outbox")
        with self.assertRaises(DomainError) as refused:
            call()
        self.assertEqual((refused.exception.code, refused.exception.retryable), ("outcome_unknown", False))
        for words in (message_id, "may already have arrived", "Nothing was sent", "telegram_delivery_resolve"):
            self.assertIn(words, refused.exception.message)
        self.assertEqual(self.read("SELECT id FROM telegram_outbox"), before)

    def test_text_is_refused_until_the_owner_settles_the_uncertain_send(self):
        first = self.send("Build finished")["message_id"]
        self.dispatch(lost=True)
        self.assert_refused(lambda: self.send("Build finished"), first)
        self.dispatch()
        self.assertEqual(self.sent, ["Build finished"])
        self.send("Build failed")
        self.dispatch()
        self.mark_delivered(first, 41)
        self.send("Build finished")
        self.dispatch()
        self.assertEqual(self.sent, ["Build finished", "Build failed", "Build finished"])

    def test_the_same_file_and_caption_are_refused_until_the_owner_settles_it(self):
        files = TelegramFiles(self.operations)
        files.sources = Sources(self.agent)

        def send_file(key, caption):
            args = {"source": {}, "expected_sha256": hashlib.sha256(DATA).hexdigest(), "send_as": "document",
                    "purpose": "update", "caption": caption}
            with self.database.transaction() as uow:
                plan = files.prepare(self.ctx, args, NS(idempotency_key=key), uow)
            files.external(self.ctx, plan)
            with self.database.transaction() as uow:
                return files.apply(self.ctx, plan, uow)

        first = send_file("one", "Report")["message_id"]
        with self.database.transaction() as uow:
            outbox = store.outbox(uow, store.message(uow, first)["outbox_id"])
            store.set_outbox(uow, outbox, state="dispatching", attempts=1, dispatch_started_at=shared.NOW)
        self.bridge.recover()
        self.assert_refused(lambda: send_file("two", "Report"), first)
        send_file("three", "Another report")
        self.mark_delivered(first, 41)
        send_file("four", "Report")


if __name__ == "__main__":
    unittest.main()
