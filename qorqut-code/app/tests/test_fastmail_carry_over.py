"""Carrying an installation made before Fastmail came under the extension contract over to it: the old selection entry leaves, one
marker is written for the agents that held the capability, the engine the entry named is kept for Paper's sender routes, nothing
secret is carried (there is none), and the token file the old entry named is never read or touched. Every value is synthetic and
nothing here contacts Fastmail."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

from qorqut.bootstrap import fastmail_carry_over as carry
from qorqut.bootstrap.legacy_selection import LEGACY_FACTORIES, effective_entries

OLD = {"factory": "qorqut_fastmail.extension:create",
       "config": {"engine_url": "http://127.0.0.1:8787", "admin_token_file": "/instance/private/engine-admin-token", "account_id": "u1a2b3c4d"}}
OTHER = {"factory": "qorqut_paper.extension:create", "config": {}}      # an extension that is not carried over
SECRET = "fake-engine-admin-token-0001-abcdefghijklmnop"


class CarryOverTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.instance = Path(temporary.name) / "instance"
        (self.instance / "config").mkdir(mode=0o700, parents=True)
        self.instance.chmod(0o700)
        self.config = self.instance / "config/extensions.json"
        self.folder = self.instance / "private/extensions/fastmail"
        self.token_file = self.instance / "private/engine-admin-token"

    def selection(self, entries, mode=0o600):
        self.config.write_text(json.dumps({"extensions": entries}, indent=2) + "\n")
        self.config.chmod(mode)

    def entries(self):
        return json.loads(self.config.read_text())["extensions"]

    def token(self):
        self.token_file.parent.mkdir(mode=0o700, exist_ok=True)
        self.token_file.write_text(SECRET + "\n")
        self.token_file.chmod(0o600)
        return self.token_file.read_bytes(), os.stat(self.token_file)

    def run_carry(self):
        errors = io.StringIO()
        with redirect_stderr(errors):
            answer = carry.carry_over(self.instance)
        return answer, errors.getvalue()

    def test_the_old_entry_leaves_the_selection_and_the_marker_is_written_first(self):
        self.selection([OTHER, OLD])
        answer, errors = self.run_carry()
        self.assertEqual((answer, errors), (True, ""))
        self.assertEqual(self.entries(), [OTHER])
        self.assertEqual(json.loads((self.folder / "switch-on.json").read_text()), {"format": 1})
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["external-engine.json", "switch-on.json"])
        for path in (self.folder, self.folder.parent, self.folder.parent.parent):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)
        for name in ("switch-on.json", "external-engine.json"):
            self.assertEqual(stat.S_IMODE(os.stat(self.folder / name).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.config).st_mode), 0o600)

    def test_the_selection_is_written_the_way_the_launcher_writes_it(self):
        self.selection([OLD, OTHER])
        self.run_carry()
        self.assertEqual(self.config.read_text(), json.dumps({"extensions": [OTHER]}, indent=2) + "\n")

    def test_there_is_nothing_secret_to_carry_and_the_token_file_the_entry_named_is_never_read_or_touched(self):
        self.selection([OLD])
        content, before = self.token()
        self.run_carry()
        self.assertEqual(self.token_file.read_bytes(), content)
        after = os.stat(self.token_file)
        self.assertEqual((after.st_mtime_ns, after.st_ino, after.st_mode), (before.st_mtime_ns, before.st_ino, before.st_mode))
        self.assertNotIn("setup.json", [path.name for path in self.folder.iterdir()])
        self.assertNotIn("connection.json", [path.name for path in self.folder.iterdir()])
        for path in self.folder.iterdir():
            self.assertNotIn(SECRET, path.read_text())

    def test_the_engine_the_entry_named_is_kept_for_paper_as_exactly_the_two_keys_and_read_back(self):
        self.selection([OLD])
        self.run_carry()
        record = json.loads((self.folder / "external-engine.json").read_text())
        self.assertEqual(record, {"engine_url": OLD["config"]["engine_url"], "admin_token_file": OLD["config"]["admin_token_file"]})
        self.assertNotIn("account_id", record)

    def test_a_file_that_is_already_there_is_kept_as_it_is_even_when_it_differs(self):
        self.selection([OLD])
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.folder.parent.parent, self.folder.parent, self.folder):
            directory.chmod(0o700)
        kept = json.dumps({"engine_url": "http://100.64.0.9:9999", "admin_token_file": "/elsewhere/token"})
        (self.folder / "external-engine.json").write_text(kept)
        (self.folder / "external-engine.json").chmod(0o600)
        self.assertEqual(self.run_carry(), (True, ""))
        self.assertEqual((self.folder / "external-engine.json").read_text(), kept)
        self.assertEqual(self.entries(), [])

    def test_a_file_that_is_there_but_cannot_be_read_is_never_replaced_and_keeps_the_entry(self):
        self.selection([OLD])
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.folder.parent.parent, self.folder.parent, self.folder):
            directory.chmod(0o700)
        (self.folder / "external-engine.json").write_text("not json")
        (self.folder / "external-engine.json").chmod(0o600)
        answer, errors = self.run_carry()
        self.assertEqual((answer, errors.strip()), (True, carry.FASTMAIL_CARRY_FAILED))
        self.assertEqual((self.folder / "external-engine.json").read_text(), "not json")
        self.assertEqual(self.entries(), [OLD])

    def test_an_entry_that_holds_no_engine_as_text_carries_none_and_still_leaves(self):
        for config in ({}, {"engine_url": "http://127.0.0.1:8787"}, {"engine_url": 5, "admin_token_file": ["x"]}, "x", None):
            with self.subTest(config=config):
                self.selection([{"factory": carry.FASTMAIL_FACTORY, "config": config}, OTHER])
                self.assertEqual(self.run_carry()[0], True)
                self.assertEqual(self.entries(), [OTHER])
                self.assertFalse((self.folder / "external-engine.json").exists())
                (self.folder / "switch-on.json").unlink()

    def test_a_second_run_finds_nothing_and_changes_nothing(self):
        self.selection([OLD, OTHER])
        self.run_carry()
        names = ("switch-on.json", "external-engine.json")
        before = (self.config.read_bytes(), [(self.folder / name).read_bytes() for name in names])
        self.assertEqual(self.run_carry(), (False, ""))
        self.assertEqual((self.config.read_bytes(), [(self.folder / name).read_bytes() for name in names]), before)

    def test_a_selection_without_the_old_entry_is_not_touched(self):
        self.selection([OTHER])
        before = self.config.read_bytes()
        self.assertEqual(self.run_carry(), (False, ""))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.folder.exists())

    def test_a_marker_that_is_already_there_is_kept_as_it_is(self):
        self.selection([OLD])
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.folder.parent.parent, self.folder.parent, self.folder):
            directory.chmod(0o700)
        (self.folder / "switch-on.json").write_text('{"format":1}')
        (self.folder / "switch-on.json").chmod(0o600)
        before = (self.folder / "switch-on.json").read_bytes()
        self.assertEqual(self.run_carry(), (True, ""))
        self.assertEqual((self.folder / "switch-on.json").read_bytes(), before)
        self.assertEqual(self.entries(), [])

    def test_a_marker_that_cannot_be_written_keeps_the_entry_for_the_next_start_and_says_so_in_one_fixed_line(self):
        self.selection([OLD])
        (self.instance / "private").write_text("a file where the private folder should be")
        answer, errors = self.run_carry()
        self.assertEqual((answer, errors.strip()), (True, carry.FASTMAIL_CARRY_FAILED))
        self.assertEqual(self.entries(), [OLD])

    def test_a_selection_that_cannot_be_read_is_one_fixed_line_and_nothing_else(self):
        for text in ("not json", json.dumps({"extensions": "x"}), json.dumps([1])):
            self.config.write_text(text)
            answer, errors = self.run_carry()
            self.assertEqual((answer, errors.strip()), (False, carry.FASTMAIL_CARRY_FAILED))
            self.assertEqual(self.config.read_text(), text)

    def test_no_selection_file_is_nothing_to_carry(self):
        self.assertEqual(self.run_carry(), (False, ""))

    def test_an_unexpected_error_is_a_fixed_line_that_names_no_value(self):
        self.selection([OLD])
        original = carry._carry_over
        carry._carry_over = lambda instance: (_ for _ in ()).throw(RuntimeError(SECRET))
        self.addCleanup(setattr, carry, "_carry_over", original)
        answer, errors = self.run_carry()
        self.assertEqual((answer, errors.strip()), (False, carry.FASTMAIL_CARRY_FAILED))
        self.assertNotIn(SECRET, errors)

    def test_the_command_line_always_exits_zero(self):
        self.selection([OLD])
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(carry.main(["--instance-root", str(self.instance)]), 0)
        self.assertEqual(self.entries(), [])

    def test_the_old_factory_is_one_of_those_the_update_reads_as_already_carried(self):
        self.assertIn(carry.FASTMAIL_FACTORY, LEGACY_FACTORIES)
        self.assertEqual(effective_entries([OLD, OTHER]), [OTHER])

    def test_the_service_start_asks_for_the_switches_of_both_converted_extensions_in_their_own_guard(self):
        source = (Path(carry.__file__).resolve().parents[1] / "service" / "runtime.py").read_text()
        self.assertIn('("google_carry_over", "google_switches_failed")', source)
        self.assertIn('("fastmail_carry_over", "fastmail_switches_failed")', source)
        self.assertEqual(source.count(".apply_switches("), 1, "one loop, one guard for each module")

    def test_the_names_are_the_ones_the_extension_and_the_launcher_use(self):
        from qorqut.service.main import CONVERTED
        self.assertIn(("fastmail", ("FASTMAIL_FACTORY",), (), "FASTMAIL_CARRY_FAILED"), CONVERTED)
        self.assertEqual((carry.FASTMAIL_ID, carry.CAPABILITY, carry.SWITCH_FILE), ("fastmail", "manage_fastmail", "switch-on.json"))


if __name__ == "__main__":
    unittest.main()
