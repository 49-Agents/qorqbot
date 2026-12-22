import os
from pathlib import Path
import sys
import tempfile
import unittest

from qorqut_operations.contracts import DomainError

import windows_access

# The extension is bundled source beside the host (qorqut-code/extensions/slack); it is not installed in the test environment.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "slack"))

from qorqut_slack import store  # noqa: E402

RECORD = {"team_id": "T1", "team_name": "Acme", "user_id": "U1", "user_name": "owner", "agent_id": "agent-1",
          "app_token": "xapp-1-SECRETAPP", "user_token": "xoxp-SECRETUSER", "connected_at": "2026-11-29T10:00:00+00:00"}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        self.file = self.root / "private" / "slack" / "connection.json"

    def test_nothing_saved_loads_none_and_creates_nothing(self):
        self.assertIsNone(store.load(self.root))
        self.assertFalse((self.root / "private").exists())

    def test_save_then_load_round_trips_with_private_modes(self):
        store.save(self.root, RECORD)
        self.assertEqual(store.load(self.root), RECORD)
        windows_access.assert_private(self, self.file, 0o600)
        windows_access.assert_private(self, self.file.parent, 0o700)
        self.assertEqual([p.name for p in self.file.parent.iterdir()], ["connection.json"])

    def test_save_replaces_an_existing_record(self):
        store.save(self.root, RECORD)
        store.save(self.root, {**RECORD, "team_name": "Other"})
        self.assertEqual(store.load(self.root)["team_name"], "Other")

    def test_file_with_wrong_mode_is_refused_and_not_read(self):
        store.save(self.root, RECORD)
        windows_access.open_to_others(self.file, 0o644)
        with self.assertRaises(DomainError) as caught:
            store.load(self.root)
        self.assertEqual(caught.exception.code, "invalid_configuration")
        self.assertNotIn("SECRET", str(caught.exception))

    def test_folder_with_wrong_mode_is_refused(self):
        store.save(self.root, RECORD)
        windows_access.open_to_others(self.file.parent, 0o755)
        with self.assertRaises(DomainError):
            store.load(self.root)

    def test_symlinked_file_is_refused(self):
        store.save(self.root, RECORD)
        target = self.root / "elsewhere.json"
        self.file.rename(target)
        self.file.symlink_to(target)
        with self.assertRaises(DomainError):
            store.load(self.root)

    def test_invalid_content_is_refused_without_echoing_it(self):
        store.save(self.root, RECORD)
        self.file.write_text('{"user_token": "xoxp-LEAK"}')
        with self.assertRaises(DomainError) as caught:
            store.load(self.root)
        self.assertNotIn("LEAK", str(caught.exception))
        self.file.write_text("not json xoxp-LEAK")
        with self.assertRaises(DomainError) as caught:
            store.load(self.root)
        self.assertNotIn("LEAK", str(caught.exception))

    def test_save_refuses_an_incomplete_record(self):
        with self.assertRaises(DomainError):
            store.save(self.root, {"team_id": "T1"})
        self.assertIsNone(store.load(self.root))

    def test_delete_removes_and_is_idempotent(self):
        store.delete(self.root)
        store.save(self.root, RECORD)
        store.delete(self.root)
        self.assertIsNone(store.load(self.root))
        store.delete(self.root)

    def test_public_has_no_token(self):
        shown = store.public(RECORD)
        self.assertEqual(set(shown), {"team_id", "team_name", "user_id", "user_name", "agent_id", "connected_at"})
        self.assertNotIn("SECRET", repr(shown))


if __name__ == "__main__":
    unittest.main()
