"""``mail_engine.owner`` records, and ``mail_engine.entry``: a real child writes its own record and stops on a matching request."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

import engine_email.instance_lock as real_lock
from qorqut_operations.contracts import DomainError
from qorqut_system.supervised_process import probe_lock

from qorqut.mail_engine import files, owner

# The stand-in engine runs through the real entry, which patches ``instance_lock`` before ``main``. It takes the same lock
# implementation the real engine uses (copied from it), takes the lock its database path names, and waits to be ended.
STUB = """\
import os
import time

from . import instance_lock


def main():
    handle = instance_lock.acquire(os.environ["EMAIL_DATABASE"] + ".lock")
    try:
        while True:
            time.sleep(0.05)
    finally:
        instance_lock.release(handle)


if __name__ == "__main__":
    main()
"""


def until(condition, seconds=15.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.05)
    return None


class Entry(unittest.TestCase):
    """A child started through ``qorqut.mail_engine.entry`` itself."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stub = self.root / "stub" / "engine_email"
        self.stub.mkdir(parents=True)
        (self.stub / "__init__.py").write_text("")
        (self.stub / "__main__.py").write_text(STUB)
        shutil.copyfile(real_lock.__file__, self.stub / "instance_lock.py")
        self.directory = self.root / "instance" / "private" / "extensions" / "mail"
        self.database = self.directory / "engine.sqlite3"
        self.instance = str((self.root / "instance").resolve())
        self.token = "launch-one"
        self.child = None

    def start(self):
        inherited = [item for item in os.environ.get("PYTHONPATH", "").split(os.pathsep) if item]
        environment = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.root), "TMPDIR": str(self.root),
                       "EMAIL_DATABASE": str(self.database),
                       "PYTHONPATH": os.pathsep.join([str(self.stub.parent), *inherited])}
        self.child = subprocess.Popen([sys.executable, "-B", "-m", "qorqut.mail_engine.entry", self.token],
                                      env=environment, cwd=str(self.root))
        self.addCleanup(self.end)
        return self.child

    def end(self):
        if self.child is not None and self.child.poll() is None:
            self.child.kill()
            self.child.wait()

    def test_the_engine_writes_its_own_record_and_stops_when_a_matching_request_names_it(self):
        child = self.start()
        record_path = self.directory / owner.OWNER_FILE
        self.assertTrue(until(record_path.exists, 10), "the ownership record did not appear")
        record = json.loads(record_path.read_text())
        self.assertEqual(set(record), set(owner.OWNER_FIELDS))
        self.assertEqual((record["format"], record["instance"], record["launch"]), (owner.FORMAT, self.instance, self.token))
        self.assertEqual(record["pid"], child.pid)
        self.assertIsInstance(record["birth"], str)
        self.assertTrue(record["birth"])
        self.assertEqual(record["lock"]["name"], "engine.sqlite3.lock")
        probe = probe_lock(self.directory, "engine.sqlite3.lock")
        self.assertFalse(probe.free)                                             # the engine holds it now
        self.assertEqual(record["lock"]["identity"], list(probe.identity))
        owner.write_stop(self.directory, owner.stop_request(instance=self.instance, launch=self.token,
                                                            pid=child.pid, birth=record["birth"]))
        self.assertEqual(child.wait(timeout=15), 0)
        self.assertFalse(record_path.exists())                                   # the engine removed its own record
        self.assertTrue(probe_lock(self.directory, "engine.sqlite3.lock").free)  # and let the lock go


class Records(unittest.TestCase):
    """The ownership record is valid, absent or invalid, and a wrong field is never a valid one."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = files.private_directory(self.root / "mail")
        self.instance = str((self.root / "instance").resolve())

    def record(self):
        return owner.owner_record(instance=self.instance, launch="first", pid=1234, birth="boot-one:1",
                                  lock_name="engine.sqlite3.lock", lock_identity=(5, 6))

    def test_a_written_record_is_valid_and_read_back_whole(self):
        value = self.record()
        owner.write_owner(self.directory, value)
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.VALID, value))

    def test_a_missing_file_is_absent_a_broken_one_is_damaged_and_a_whole_record_of_another_instance_is_foreign(self):
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.ABSENT, None))
        path = self.directory / owner.OWNER_FILE
        path.write_bytes(b"")
        path.chmod(0o600)
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.DAMAGED, None))     # an empty file exists
        path.write_bytes(b"{not json")
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.DAMAGED, None))
        foreign = self.record()
        foreign["instance"] = "/somewhere/else"
        owner.write_owner(self.directory, foreign)
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.FOREIGN, None))
        foreign["pid"] = True                                      # broken as well as foreign: damaged wins
        owner.write_owner(self.directory, foreign)
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.DAMAGED, None))

    def test_a_record_with_a_wrong_field_type_is_damaged(self):
        wrong = {"pid": True, "birth": 5, "launch": "",
                 "lock": {"name": "engine.sqlite3.lock", "identity": ["5", "6"]}}
        for name, value in wrong.items():
            record = self.record()
            record[name] = value
            owner.write_owner(self.directory, record)
            self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.DAMAGED, None), name)

    def test_a_bool_format_is_not_the_int_one(self):
        record = self.record()
        record["format"] = True                                    # equal to 1 in Python, but not the record's int
        owner.write_owner(self.directory, record)
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.DAMAGED, None))

    def test_an_out_of_range_pid_or_an_empty_birth_is_damaged(self):
        wrong = [("pid", 0), ("pid", -5), ("pid", 0x100000000), ("birth", "")]
        for name, value in wrong:
            record = self.record()
            record[name] = value
            owner.write_owner(self.directory, record)
            self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.DAMAGED, None), (name, value))

    def test_a_short_file_of_nested_brackets_is_damaged(self):
        path = self.directory / owner.OWNER_FILE
        path.write_bytes(b"[" * 4000)                             # under the size cap, and not a record
        path.chmod(0o600)
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.DAMAGED, None))
        deep = b"[" * 20000                                       # parsing this raises RecursionError itself
        with mock.patch.object(owner.files, "read_private", return_value=deep):
            self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.DAMAGED, None))

    def test_a_stop_request_and_a_published_note_are_checked_the_same_way(self):
        request = owner.stop_request(instance=self.instance, launch="first", pid=1234, birth="boot-one:1")
        request["pid"] = True
        owner.write_stop(self.directory, request)
        self.assertEqual(owner.read_stop(self.directory, self.instance), (owner.INVALID, None))
        note = owner.published_note(owner.launch_note(instance=self.instance, launch="first"),
                                    url="http://127.0.0.1:1", pid=1234, started_at="now")
        note["pid"] = True
        owner.write_launch(self.directory, note)
        self.assertEqual(owner.read_launch(self.directory, self.instance), (owner.INVALID, None))
        note = owner.published_note(owner.launch_note(instance=self.instance, launch="first"),
                                    url="http://127.0.0.1:1", pid=0, started_at="now")
        owner.write_launch(self.directory, note)
        self.assertEqual(owner.read_launch(self.directory, self.instance), (owner.INVALID, None))

    def test_an_interrupted_write_of_the_record_leaves_the_old_one_or_none_and_never_a_damaged_one(self):
        path = self.directory / owner.OWNER_FILE
        value = self.record()
        owner.write_owner(self.directory, value)
        with mock.patch.object(files.os, "replace", side_effect=OSError(13, "denied", str(self.directory))):
            with self.assertRaises(DomainError) as caught:
                owner.write_owner(self.directory, {**value, "launch": "second"})
        self.assertEqual(caught.exception.code, "invalid_configuration")
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.VALID, value))   # the old record, whole
        self.assertEqual(os.listdir(self.directory), [owner.OWNER_FILE])                          # no temporary file
        self.assertEqual(json.loads(path.read_text()), value)
        os.unlink(path)                                                                            # killed before the first rename
        with mock.patch.object(files.os, "replace", side_effect=OSError(13, "denied", str(self.directory))):
            with self.assertRaises(DomainError):
                owner.write_owner(self.directory, value)
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.ABSENT, None))
        self.assertEqual(os.listdir(self.directory), [])

    def test_a_temporary_file_left_by_a_kill_is_not_evidence_of_a_record(self):
        leftover = self.directory / f".{owner.OWNER_FILE}.{uuid.uuid4().hex}"
        leftover.write_bytes(b'{"format":')
        leftover.chmod(0o600)
        self.assertEqual(owner.read_owner(self.directory, self.instance), (owner.ABSENT, None))
        owner.write_owner(self.directory, self.record())
        self.assertEqual(owner.read_owner(self.directory, self.instance)[0], owner.VALID)        # the stray name is ignored


class LockFiles(unittest.TestCase):
    """A saved lock names the live lock file by inode, on the live volume of the folder, across a restart."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = files.private_directory(Path(temporary.name) / "mail")
        self.name = "engine.sqlite3.lock"
        handle = real_lock.acquire(self.directory / self.name)
        self.addCleanup(real_lock.release, handle)
        self.probe = probe_lock(self.directory, self.name)
        self.assertFalse(self.probe.free)

    def saved(self, identity=None):
        first = identity or self.probe.identity
        return {"name": self.name, "identity": [first[0], first[1]]}

    def test_a_saved_lock_matches_the_same_file_even_after_a_restart(self):
        self.assertTrue(owner.lock_matches(self.saved(), directory=self.directory, name=self.name, identity=self.probe.identity))
        moved = self.saved((self.probe.identity[0] + 7, self.probe.identity[1]))    # a device number from another boot
        self.assertTrue(owner.lock_matches(moved, directory=self.directory, name=self.name, identity=self.probe.identity))

    def test_a_replaced_lock_file_or_another_name_does_not_match(self):
        replaced = self.saved((self.probe.identity[0], self.probe.identity[1] + 1))
        self.assertFalse(owner.lock_matches(replaced, directory=self.directory, name=self.name, identity=self.probe.identity))
        self.assertFalse(owner.lock_matches(self.saved(), directory=self.directory, name="other.lock", identity=self.probe.identity))
        malformed = {"name": self.name, "identity": "12"}
        self.assertFalse(owner.lock_matches(malformed, directory=self.directory, name=self.name, identity=self.probe.identity))


if __name__ == "__main__":
    unittest.main()