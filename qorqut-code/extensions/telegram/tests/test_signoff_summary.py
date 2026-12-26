"""The daily summary in Telegram: one message for all that waits, and a card of its own only where the notification is on."""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import sys
from pathlib import Path
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from qorqut_telegram.signoffs import SignoffBridge

NOW = "2026-11-12T15:00:00.000000Z"


def card(identity, title, *, notify=False, operation="email_send"):
    return {"id": identity, "title": title, "operation_name": operation, "created_at": "2026-11-09T15:00:00.000000Z",
            "project_name": "Harbor", "attention": {"notify": notify}}


class SummaryTests(unittest.TestCase):
    def reconcile(self, *deliveries):
        """The notices and the card posts one reconcile makes; a notice of a key already sent is not made again."""
        class Unit:
            def __enter__(self): return NS()
            def __exit__(self, *_): return False
        bridge = object.__new__(SignoffBridge)
        bridge.bridge = NS(now=lambda: NOW, write=lambda _: Unit(), wake=lambda: None, config=NS(dashboard_origin="https://app.test"),
                           application=NS(signoffs=NS(notifications=NS(deliveries_in=lambda ctx, uow: {"items": list(deliveries)}))),
                           runtime=NS())
        bridge._fingerprint = bridge._swept_at = None
        posts, notices = [], self.notices
        bridge.context = lambda uow: NS(principal_id="owner")
        bridge._needs_post = lambda *_: True
        bridge._create_post = lambda uow, ctx, delivery, item, state, now: posts.append(item["id"])
        for name in ("_current_posts", "_refreshable", "_send_failures", "_status_notices", "_release_held", "release_predecessors"):
            setattr(bridge, name, lambda *_: [])

        def notice(_bridge, uow, chat, text, key):
            created = key not in notices
            notices.setdefault(key, text)
            return None, None, created
        with patch("qorqut_telegram.signoffs.enqueue_notice", notice), patch("qorqut_telegram.signoffs.store.get_state", return_value={}):
            bridge.reconcile()
        return posts

    def setUp(self):
        self.notices = {}

    def test_what_waits_long_is_one_message_and_only_a_card_with_its_notification_on_is_posted(self):
        summary = {"id": "s1", "kind": "summary", "items": [card("a", "Reply to Linden"), card("b", "Book the hall", notify=True),
                                                            card("c", "Send personal WhatsApp message", operation="whatsapp_send")]}
        for _ in range(2):
            self.assertEqual(self.reconcile(summary), ["b"])
        self.assertEqual(list(self.notices), ["summary:s1"])
        text = self.notices["summary:s1"]
        self.assertTrue(text.startswith("Still waiting for you: 3\n• Reply to Linden (Harbor, 3 days)\n• Book the hall"))
        self.assertIn("• Send personal WhatsApp message (Harbor, 3 days)", text)
        self.assertNotIn("more in the app", text)

    def test_a_personal_message_with_its_notification_on_is_posted_like_any_other_card(self):
        for operation in ("whatsapp_send", "whatsapp_send_file", "slack_send", "imessage_send"):
            self.assertEqual(self.reconcile({"id": "d1", "kind": "individual",
                                             "items": [card("c", "Send a message", notify=True, operation=operation)]}), ["c"], operation)
        self.assertEqual(self.notices, {})


if __name__ == "__main__":
    unittest.main()
