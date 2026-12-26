"""An installation made before WhatsApp came under the extension contract is carried over to it: the binding, the secret,
the unfinished-setup marker and the helper's data folder move into the extension's private folder with their modes, the
binding keeps naming the same agent and account, the old selection entry goes in every case, because the service cannot
start while it is there, and a failure at any step leaves the files that are left to the next start. Nothing contacts WhatsApp; the files are made here."""
import contextlib
import errno
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

from qorqut.bootstrap import whatsapp_carry_over as carry
from qorqut_system import private_files

from whatsapp_runtime import FACTORY, REF, SECRET, Instance, binding, digest_of


class Base(unittest.TestCase):
    def setUp(self):
        self.instance = Instance(self)
        self.root = self.instance.root

    def run_over(self, root=None):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()) as out:
            result = carry.carry_over(root or self.root)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn(SECRET, errors.getvalue())
        return result, errors.getvalue()

    def selection(self):
        path = self.root / "config" / "extensions.json"
        return json.loads(path.read_text())["extensions"] if path.exists() else None

    def old_tree(self):
        return {name: self.instance.tree(self.root / name) for name in ("private/whatsapp",) if (self.root / name).exists()}

    def moved(self):
        """What the new private folder holds, and what is left of the old places."""
        folder = binding.private_path(self.root)
        return self.instance.tree(folder) if folder.exists() else {}

    def left(self):
        return [name for name in (carry.OLD_BINDING, carry.OLD_KEY, carry.OLD_MARKER, carry.OLD_DATA)
                if os.path.lexists(self.root / name)]


class MoveTest(Base):
    def test_an_installation_with_no_whatsapp_has_nothing_to_carry(self):
        (self.root / "config").mkdir(mode=0o700)
        (self.root / "config" / "extensions.json").write_text(json.dumps({"extensions": [
            {"factory": "qorqut_google_calendar.extension:create", "config": {}}]}))
        before = self.instance.tree(self.root)
        self.assertEqual(self.run_over(), (False, ""))
        self.assertEqual(self.instance.tree(self.root), before)
        self.assertEqual(carry.carry_over(self.root / "absent"), False)

    def test_everything_moves_with_its_modes_and_the_phone_stays_linked(self):
        self.instance.old_layout()
        data_before = self.instance.tree(self.root / "private" / "whatsapp")
        result, errors = self.run_over()
        self.assertEqual((result, errors), (True, ""))
        self.assertEqual(self.left(), [])
        folder = binding.private_path(self.root)
        # The data folder is the same tree under its new name: every file with its mode and bytes, folders with theirs.
        self.assertEqual(self.instance.tree(binding.data_path(self.root)), data_before)
        self.assertEqual(self.instance.mode(binding.data_path(self.root)), 0o700)
        self.assertEqual(self.instance.mode(binding.data_path(self.root) / "session.sqlite3"), 0o600)
        # The secret is the same bytes with the same mode.
        self.assertEqual(binding.send_secret_path(self.root).read_text(), SECRET)
        self.assertEqual(self.instance.mode(binding.send_secret_path(self.root)), 0o600)
        # The binding names the same agent, helper and account; only the secret's path is the new one.
        value = json.loads(binding.root_binding(self.root).read_text())
        old = self.instance.binding_value(secret_file=self.root / "private" / "whatsapp-personal-send.key")
        old["managed_send"]["secret_file"] = str(binding.send_secret_path(self.root))
        self.assertEqual(value, old)
        self.assertEqual(self.instance.mode(binding.root_binding(self.root)), 0o600)
        loaded = binding.load_binding(self.root)
        self.assertEqual((loaded["agent_id"], loaded["managed_send"]["account_ref"]), (self.instance.agent, REF))
        self.assertTrue(binding.linked(self.root))
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["binding.json", "data", "send.key"])
        self.assertEqual(self.instance.mode(folder), 0o700)
        self.assertEqual(self.instance.mode(folder.parent), 0o700)

    def test_the_index_the_messages_and_the_receipts_come_along(self):
        import sqlite3
        from contextlib import closing
        self.instance.old_layout()
        with closing(sqlite3.connect(self.root / "private" / "whatsapp" / "messages.sqlite3")) as connection:
            connection.execute("INSERT INTO send_requests VALUES ('qorqut-job-1', 'f', 'c', 'MSG9', 'accepted', 1800000000)")
            connection.commit()
        self.run_over()
        with closing(sqlite3.connect(binding.data_path(self.root) / "messages.sqlite3")) as connection:
            self.assertEqual(connection.execute("SELECT text FROM messages").fetchall(), [("Hello there",)])
            self.assertEqual(connection.execute("SELECT account_ref FROM send_requests JOIN (SELECT value AS account_ref FROM metadata "
                                                "WHERE key='account_ref') WHERE request_id='qorqut-job-1'").fetchall(), [(REF,)])

    def test_sockets_and_locks_are_not_moved_and_an_older_folder_is_not_touched(self):
        self.instance.old_layout()
        older = self.root / "private" / "whatsapp-personal"
        self.instance.put(older / "session.sqlite3", b"an older layout's file")
        before = self.instance.tree(older)
        (self.root / "run" / "wa").mkdir(parents=True, mode=0o700)
        (self.root / "run" / "wa" / "read.sock").write_bytes(b"")
        self.run_over()
        self.assertEqual(self.instance.tree(older), before)
        self.assertTrue((self.root / "run" / "wa" / "read.sock").exists())
        self.assertFalse((binding.private_path(self.root) / "read.sock").exists())

    def test_the_old_selection_entry_goes_and_the_others_stay(self):
        self.instance.old_layout()
        before = self.root / "config" / "extensions.json"
        mode = self.instance.mode(before)
        self.run_over()
        self.assertEqual(self.selection(), [{"factory": "qorqut_google_calendar.extension:create", "config": {}}])
        self.assertEqual(self.instance.mode(before), mode)
        self.assertEqual(before.read_text(), json.dumps({"extensions": self.selection()}, indent=2) + "\n")

    def test_a_read_only_binding_with_an_unfinished_setup_keeps_its_marker(self):
        self.instance.old_layout(version=1, marker=True)
        self.run_over()
        self.assertEqual(self.left(), [])
        self.assertEqual(json.loads(binding.setup_marker_path(self.root).read_text()), {"version": 1, "agent_id": self.instance.agent})
        loaded = binding.load_binding(self.root)
        self.assertEqual(loaded["version"], 1)
        self.assertFalse(binding.send_secret_path(self.root).exists())

    def test_a_second_run_has_nothing_left_to_do(self):
        self.instance.old_layout()
        self.run_over()
        before = self.moved()
        self.assertEqual(self.run_over(), (False, ""))
        self.assertEqual(self.moved(), before)

    def test_files_alone_are_carried_when_the_selection_has_no_entry(self):
        self.instance.old_layout(selection=False)
        self.assertEqual(self.run_over(), (True, ""))
        self.assertEqual(self.left(), [])
        self.assertTrue(binding.linked(self.root))

    def test_the_entry_alone_is_removed_when_there_is_nothing_else(self):
        self.instance.put(self.root / "config" / "extensions.json", json.dumps({"extensions": [{"factory": FACTORY, "config": {}}]}).encode())
        self.assertEqual(self.run_over(), (True, ""))
        self.assertEqual(self.selection(), [])
        self.assertFalse(binding.private_path(self.root).exists())

    def test_main_always_exits_zero_and_prints_no_key(self):
        self.instance.old_layout()
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(carry.main(["--instance-root", str(self.root)]), 0)
            with mock.patch.object(carry, "carry_over", side_effect=RuntimeError(SECRET)):
                self.assertEqual(carry.main(["--instance-root", str(self.root)]), 0)
        self.assertEqual(errors.getvalue().strip(), carry.WHATSAPP_CARRY_FAILED)
        self.assertNotIn(SECRET, errors.getvalue())


class RunningTest(Base):
    def test_nothing_moves_while_the_connector_holds_its_lock_and_the_next_start_carries_it(self):
        import fcntl
        self.instance.old_layout()
        before = self.instance.tree(self.root / "private")
        descriptor = os.open(self.root / "private" / "whatsapp" / "reader.lock", os.O_RDWR)
        self.addCleanup(lambda: os.close(descriptor) if descriptor is not None else None)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result, errors = self.run_over()
        self.assertEqual((result, errors.strip()), (True, carry.WHATSAPP_CARRY_RUNNING))
        self.assertEqual(self.instance.tree(self.root / "private"), before)
        self.assertEqual(self.left(), [carry.OLD_BINDING, carry.OLD_KEY, carry.OLD_DATA])
        self.assertEqual(self.selection(), [{"factory": "qorqut_google_calendar.extension:create", "config": {}}])
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
        descriptor = None
        self.assertEqual(self.run_over(), (True, ""))
        self.assertEqual(self.left(), [])
        self.assertTrue(binding.linked(self.root))


class InterruptedTest(Base):
    """A failure after any one write or move leaves the rest for the next start, which finishes the same result."""

    def points(self):
        real_rename, real_remove, real_write = os.rename, private_files.remove_entry, carry.atomic_write
        counts = {"n": 0}

        def count(real):
            def wrapper(*args, **kwargs):
                counts["n"] += 1
                return real(*args, **kwargs)
            return wrapper
        self.instance.old_layout(marker=True)
        with mock.patch.object(os, "rename", count(real_rename)), mock.patch.object(private_files, "remove_entry", count(real_remove)), \
                mock.patch.object(carry, "atomic_write", count(real_write)):
            carry.carry_over(self.root)
        return counts["n"]

    def test_an_interruption_at_every_step_is_finished_by_the_next_start(self):
        steps = self.points()
        self.assertEqual(steps, 6)       # the key, the binding and its removal, the marker, the data, the selection
        for failing in range(1, steps + 1):
            with self.subTest(step=failing):
                case = Instance(self)
                case.agent = self.instance.agent
                case.old_layout(marker=True)
                calls = {"n": 0}

                def fail_at(real):
                    def wrapper(*args, **kwargs):
                        calls["n"] += 1
                        if calls["n"] == failing:
                            raise OSError(errno.EIO, "injected")
                        return real(*args, **kwargs)
                    return wrapper
                real = (os.rename, private_files.remove_entry, carry.atomic_write)
                errors = io.StringIO()
                with mock.patch.object(os, "rename", fail_at(real[0])), mock.patch.object(private_files, "remove_entry", fail_at(real[1])), \
                        mock.patch.object(carry, "atomic_write", fail_at(real[2])), contextlib.redirect_stderr(errors):
                    self.assertTrue(carry.carry_over(case.root))
                self.assertIn(carry.WHATSAPP_CARRY_FAILED, errors.getvalue())
                self.assertNotIn(SECRET, errors.getvalue())
                # The entry does not wait for the files: a file that is left is what the next start goes by.
                selected = [item["factory"] for item in json.loads((case.root / "config/extensions.json").read_text())["extensions"]]
                self.assertEqual(FACTORY in selected, failing == steps)
                self.assertEqual(any(os.path.lexists(case.root / name) for name in (carry.OLD_BINDING, carry.OLD_KEY, carry.OLD_MARKER,
                                                                                    carry.OLD_DATA)), failing != steps)
                with contextlib.redirect_stderr(io.StringIO()) as again:
                    self.assertTrue(carry.carry_over(case.root))
                self.assertEqual(again.getvalue(), "")
                complete = Instance(self)
                complete.agent = self.instance.agent
                complete.old_layout(marker=True)
                carry.carry_over(complete.root)
                expected = {name: (mode, kind) for name, (mode, kind) in complete.tree(binding.private_path(complete.root)).items()
                            if not name.endswith(".sqlite3")}
                found = {name: (mode, kind) for name, (mode, kind) in case.tree(binding.private_path(case.root)).items()
                         if not name.endswith(".sqlite3")}
                self.assertEqual(sorted(found), sorted(expected))
                self.assertEqual({name: mode for name, (mode, _) in found.items()}, {name: mode for name, (mode, _) in expected.items()})
                self.assertEqual(binding.load_binding(case.root)["managed_send"]["account_ref"], REF)
                self.assertEqual(binding.send_secret_path(case.root).read_text(), SECRET)
                self.assertEqual([n for n in (carry.OLD_BINDING, carry.OLD_KEY, carry.OLD_MARKER, carry.OLD_DATA)
                                  if os.path.lexists(case.root / n)], [])
                self.assertEqual([item["factory"] for item in json.loads((case.root / "config/extensions.json").read_text())["extensions"]],
                                 ["qorqut_google_calendar.extension:create"])


class LeftInPlaceTest(Base):
    def test_a_secret_that_is_not_private_stays_where_it_is_and_the_entry_goes(self):
        self.instance.old_layout()
        key = self.root / "private" / "whatsapp-personal-send.key"
        key.chmod(0o644)
        result, errors = self.run_over()
        self.assertEqual((result, errors.strip()), (True, carry.WHATSAPP_CARRY_FAILED))
        self.assertEqual(key.read_text(), SECRET)
        self.assertEqual(self.selection(), [{"factory": "qorqut_google_calendar.extension:create", "config": {}}])
        # Everything that could be carried was; the next start retries the secret and the binding that names it.
        self.assertTrue(binding.data_path(self.root).is_dir())

    def test_a_binding_the_old_extension_would_not_accept_stays(self):
        self.instance.old_layout()
        path = self.root / "config" / "whatsapp-personal.json"
        value = json.loads(path.read_text())
        value["agent_id"] = "not-a-uuid"
        path.write_text(json.dumps(value))
        result, errors = self.run_over()
        self.assertEqual((result, errors.strip()), (True, carry.WHATSAPP_CARRY_FAILED))
        self.assertEqual(json.loads(path.read_text()), value)
        self.assertEqual(self.selection(), [{"factory": "qorqut_google_calendar.extension:create", "config": {}}])
        self.assertFalse(binding.root_binding(self.root).exists())

    def test_new_files_already_there_win_and_the_old_ones_are_left(self):
        self.instance.old_layout()
        folder = binding.make_private(self.root)
        self.instance.put(folder / "send.key", b"b" * 64)
        result, errors = self.run_over()
        self.assertEqual((result, errors.strip()), (True, carry.WHATSAPP_CARRY_CONFLICT))
        self.assertEqual((folder / "send.key").read_bytes(), b"b" * 64)
        self.assertEqual((self.root / "private" / "whatsapp-personal-send.key").read_text(), SECRET)
        self.assertEqual(self.selection(), [{"factory": "qorqut_google_calendar.extension:create", "config": {}}])

    def test_the_same_secret_in_both_places_is_not_a_conflict(self):
        self.instance.old_layout()
        folder = binding.make_private(self.root)
        self.instance.put(folder / "send.key", SECRET.encode())
        self.assertEqual(self.run_over(), (True, ""))
        self.assertFalse((self.root / "private" / "whatsapp-personal-send.key").exists())

    def test_a_data_folder_the_new_place_already_fills_is_kept_and_the_old_one_stays(self):
        self.instance.old_layout()
        folder = binding.make_private(self.root)
        self.instance.put(folder / "data" / "session.sqlite3", b"newer")
        result, errors = self.run_over()
        self.assertEqual((result, errors.strip()), (True, carry.WHATSAPP_CARRY_CONFLICT))
        self.assertEqual((folder / "data" / "session.sqlite3").read_bytes(), b"newer")
        self.assertTrue((self.root / "private" / "whatsapp" / "session.sqlite3").exists())

    def test_an_empty_folder_in_the_way_of_the_data_is_replaced(self):
        self.instance.old_layout()
        binding.make_private(self.root)
        private_files.make_private_directory(binding.data_path(self.root))
        self.assertEqual(self.run_over(), (True, ""))
        self.assertTrue(binding.linked(self.root))

    def test_a_selection_that_cannot_be_read_still_carries_the_files_and_says_so(self):
        self.instance.old_layout()
        (self.root / "config" / "extensions.json").write_text("{not json")
        result, errors = self.run_over()
        self.assertEqual((result, errors.strip()), (True, carry.WHATSAPP_CARRY_FAILED))
        self.assertEqual(self.left(), [])


if __name__ == "__main__":
    unittest.main()
