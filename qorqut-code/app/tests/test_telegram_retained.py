"""Telegram is a built-in contract extension now: its old selection entry is carried over, its old storage is kept frozen
for stores that still hold it, and its tool names stay current."""

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest


class TelegramRetentionTest(unittest.TestCase):
    def test_the_legacy_selection_drops_the_old_telegram_entry_like_other_converted_packages(self):
        from qorqut.bootstrap.legacy_selection import effective_entries

        telegram = {"factory": "qorqut_telegram.extension:create", "config": {}}
        paper = {"factory": "qorqut_paper.extension:create", "config": {}}
        fastmail = {"factory": "qorqut_fastmail.extension:create", "config": {}}
        self.assertEqual(effective_entries([telegram, fastmail, paper]), [paper])

    def test_telegram_and_content_have_frozen_storage_until_adopted(self):
        from qorqut.composition import retired_storage

        self.assertEqual(set(retired_storage.GROUPS), {"content", "telegram"})
        self.assertEqual(set(retired_storage.MARKERS), {"content", "telegram"})
        self.assertEqual(retired_storage.OWNERS, {"content", "telegram", "telegram-media"})
        self.assertEqual(retired_storage.carried({"telegram_state", "content_session_invocations"}), ("content", "telegram"))
        # Once the store's record names Telegram (the offline adoption), its frozen storage is no longer composed.
        self.assertEqual(retired_storage.carried({"telegram_state"}, {"telegram"}), ())

    def test_telegram_tools_are_not_treated_as_removed(self):
        from qorqut import retired_operations

        names = {"telegram_send", "telegram_send_file", "telegram_history", "telegram_delivery_get", "telegram_notify",
                 "telegram_status", "telegram_delivery_resolve"}
        self.assertFalse(names & retired_operations.REMOVED)
        self.assertIn("cloudflare_api_request", retired_operations.REMOVED)
        self.assertIn("content_session_start", retired_operations.REMOVED)
        overrides = {name: "deny" for name in names}
        registry = SimpleNamespace(known=lambda name: False)
        self.assertEqual(retired_operations.without_removed(overrides, registry), overrides)

    def test_telegram_is_built_in_and_no_longer_an_optional_bundle(self):
        from qorqut.agentic.text import INDEX_PATHS
        # Loaded by its location, as test_extension_bundle.py does: the distribution tool is not on the app's path.
        path = Path(__file__).resolve().parents[2] / "tools" / "distribution" / "native_extension.py"
        spec = importlib.util.spec_from_file_location("tool_native_extension", path)
        native_extension = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(native_extension)

        self.assertEqual(INDEX_PATHS["telegram"], "qorqut_telegram/index.json")
        self.assertNotIn("telegram", native_extension.FACTORIES)
        manifest = Path(__file__).resolve().parents[2] / "extensions" / "telegram" / "extension.yaml"
        self.assertIn("delivery: built-in", manifest.read_text())

    def test_the_reply_text_is_declared_at_the_package_root_and_proven_in_the_extension(self):
        from qorqut.agentic.text import parse_index
        from qorqut_agentic.behavior import sources

        folder = Path(__file__).resolve().parents[2] / "extensions" / "telegram"
        entries = parse_index((folder / "code" / "qorqut_telegram" / "index.json").read_bytes())
        self.assertEqual([(entry["id"], entry["path"], entry["source_site"]) for entry in entries],
                         [("telegram-guidance", "qorqut_telegram/guidance.md", "qorqut_telegram/extension.py:guidance")])
        self.assertFalse((folder / "code" / "qorqut_telegram" / "resources").exists())
        # The text stays in the instruction library, at the path this declaration names; the path an export made before the
        # contract folder declared is retired, so it still resolves for the updates retained from one.
        self.assertEqual(sources.location("telegram", "qorqut_telegram/guidance.md"),
                         sources.ROOT + "/telegram/qorqut_telegram/guidance.md")
        self.assertIn(("telegram", "qorqut_telegram/guidance.md"), sources.locations())
        self.assertNotIn(("telegram", "qorqut_telegram/guidance.md"), sources.retired())
        self.assertIn(("telegram", "qorqut_telegram/resources/telegram-replies.md"), sources.retired())

    def test_the_restored_reply_hook_declares_the_tables_it_reads(self):
        package = Path(__file__).resolve().parents[2] / "extensions" / "telegram" / "code"
        sys.path.insert(0, str(package))
        self.addCleanup(sys.path.remove, str(package))
        from qorqut_telegram.extension import Telegram

        self.assertEqual(getattr(Telegram, "reply_notification_tables", None),
                         frozenset({"telegram_messages", "agent_profiles", "principals"}))


if __name__ == "__main__":
    unittest.main()
