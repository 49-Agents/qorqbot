import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from qorqut_operations.contracts import DomainError
# The extension is bundled source beside the host (qorqut-code/extensions/slack/code); it is not installed in the test environment.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "slack" / "code"))

from qorqut_slack import store  # noqa: E402

RECORD = {"team_id": "T1", "team_name": "Acme", "user_id": "U1", "user_name": "owner", "agent_id": "agent-1",
          "app_token": "xapp-1-SECRETAPP", "user_token": "xoxp-SECRETUSER", "connected_at": "2026-11-29T10:00:00+00:00"}
TOKENS = {"app_token": "xapp-1-SECRETAPP", "user_token": "xoxp-SECRETUSER"}
IDENTITY = {key: value for key, value in RECORD.items() if key not in TOKENS}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        os.chmod(self.root, 0o700)
        self.folder = self.root / "private" / "extensions" / "slack"
        self.file = self.folder / "connection.json"
        self.setup = self.folder / "setup.json"

    def test_nothing_saved_loads_none_and_creates_nothing(self):
        self.assertIsNone(store.load(self.root))
        self.assertFalse((self.root / "private").exists())

    def test_save_writes_the_tokens_to_the_set_up_file_and_the_rest_beside_it_with_private_modes(self):
        store.save(self.root, RECORD)
        self.assertEqual(store.load(self.root), RECORD)
        self.assertEqual(json.loads(self.setup.read_bytes()), TOKENS)
        self.assertEqual(json.loads(self.file.read_bytes()), IDENTITY)
        for path in (self.file, self.setup):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["connection.json", "setup.json"])

    def test_the_two_files_join_only_when_both_are_there(self):
        store.save(self.root, RECORD)
        self.assertEqual(store.present(self.root), (True, True))
        self.setup.unlink()
        self.assertIsNone(store.load(self.root))
        self.assertEqual(store.present(self.root), (False, True))
        store.save(self.root, RECORD)
        self.file.unlink()
        self.assertIsNone(store.load(self.root))
        self.assertEqual(store.present(self.root), (True, False))

    def test_save_replaces_an_existing_record(self):
        store.save(self.root, RECORD)
        store.save(self.root, {**RECORD, "team_name": "Other"})
        self.assertEqual(store.load(self.root)["team_name"], "Other")

    def test_save_identity_replaces_only_the_identity_and_ignores_other_keys(self):
        store.save(self.root, RECORD)
        store.save_identity(self.root, {**RECORD, "team_name": "Other"})
        self.assertEqual(json.loads(self.file.read_bytes()), {**IDENTITY, "team_name": "Other"})
        self.assertEqual(json.loads(self.setup.read_bytes()), TOKENS)

    def test_a_file_with_the_wrong_mode_is_refused_and_not_read(self):
        for path in (self.file, self.setup):
            with self.subTest(file=path.name):
                store.save(self.root, RECORD)
                os.chmod(path, 0o644)
                with self.assertRaises(DomainError) as caught:
                    store.load(self.root)
                self.assertEqual(caught.exception.code, "invalid_configuration")
                self.assertNotIn("SECRET", str(caught.exception))
                os.chmod(path, 0o600)

    def test_a_folder_with_the_wrong_mode_is_refused(self):
        store.save(self.root, RECORD)
        os.chmod(self.folder, 0o755)
        with self.assertRaises(DomainError):
            store.load(self.root)

    def test_a_symlinked_file_is_refused(self):
        for path in (self.file, self.setup):
            with self.subTest(file=path.name):
                store.save(self.root, RECORD)
                target = self.root / "elsewhere.json"
                path.rename(target)
                path.symlink_to(target)
                with self.assertRaises(DomainError):
                    store.load(self.root)
                path.unlink()
                target.unlink()

    def test_invalid_content_is_refused_without_echoing_it(self):
        for path in (self.file, self.setup):
            with self.subTest(file=path.name):
                store.save(self.root, RECORD)
                path.write_text('{"user_token": "xoxp-LEAK"}')
                with self.assertRaises(DomainError) as caught:
                    store.load(self.root)
                self.assertNotIn("LEAK", str(caught.exception))
                path.write_text("not json xoxp-LEAK")
                with self.assertRaises(DomainError) as caught:
                    store.load(self.root)
                self.assertNotIn("LEAK", str(caught.exception))

    def test_a_set_up_file_with_a_missing_or_extra_key_is_refused(self):
        store.save(self.root, RECORD)
        for content in ({"app_token": TOKENS["app_token"]}, {**TOKENS, "key": "x"}, {**TOKENS, "user_token": 7}):
            self.setup.write_text(json.dumps(content))
            with self.assertRaises(DomainError):
                store.load(self.root)

    def test_save_refuses_an_incomplete_record(self):
        with self.assertRaises(DomainError):
            store.save(self.root, {"team_id": "T1"})
        self.assertIsNone(store.load(self.root))

    def test_delete_removes_both_files_and_is_idempotent(self):
        store.delete(self.root)
        store.save(self.root, RECORD)
        store.delete(self.root)
        self.assertIsNone(store.load(self.root))
        self.assertEqual(store.present(self.root), (False, False))
        store.delete(self.root)

    def test_public_has_no_token(self):
        shown = store.public(RECORD)
        self.assertEqual(set(shown), {"team_id", "team_name", "user_id", "user_name", "agent_id", "connected_at"})
        self.assertNotIn("SECRET", repr(shown))


if __name__ == "__main__":
    unittest.main()
