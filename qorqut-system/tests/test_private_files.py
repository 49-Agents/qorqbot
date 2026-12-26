"""Private files: a folder and a file that only this user can use."""
import errno
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

from qorqut_system import private_files
from qorqut_system.errors import PrivateFileError

import windows_helpers as helpers


class SyncTree(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        if os.name == "nt":
            private_files.make_private_directory(self.root)

    @unittest.skipIf(os.name == "nt", "this system flushes every file system in one call")
    def test_this_system_flushes_everything_in_one_call(self):
        with mock.patch.object(os, "sync") as sync:
            self.assertIsNone(private_files.sync_tree(self.root))
        sync.assert_called_once_with()

    @unittest.skipIf(os.name != "nt", "this system has no call that flushes everything")
    def test_windows_flushes_each_file_because_a_folder_cannot_be_flushed(self):
        (self.root / "deep").mkdir()
        for name in ("one", "deep/two", "deep/three"):
            (self.root / name).write_bytes(b"x")
        with mock.patch.object(os, "fsync") as flush:
            self.assertIsNone(private_files.sync_tree(self.root))
        self.assertEqual(flush.call_count, 3)

    @unittest.skipIf(os.name != "nt", "this system does not read the folder")
    def test_a_folder_that_is_missing_is_refused(self):
        with self.assertRaises(FileNotFoundError):
            private_files.sync_tree(self.root / "missing")


class Executable(unittest.TestCase):
    """Whether this system lets this user run a file, asked of the layer."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        private_files.make_private_directory(self.root)   # a private file is written in a private folder

    def test_a_file_the_layer_made_runnable_is_one(self):
        path = private_files.write_private_file(self.root, "program", b"#!/bin/sh\n")
        private_files.set_private(path, mode=0o755)
        self.assertTrue(private_files.is_executable(path))

    @unittest.skipIf(os.name == "nt", "Windows keeps the mode in the file's own rules, not in a bit")
    def test_a_file_without_the_owners_execute_bit_is_not_one(self):
        path = private_files.write_private_file(self.root, "data", b"data")
        private_files.set_private(path, mode=0o600)
        self.assertFalse(private_files.is_executable(path))

    @unittest.skipIf(os.name == "nt", "Windows keeps the mode in the file's own rules, not in a bit")
    def test_a_link_answers_for_the_file_it_names_as_running_it_would(self):
        data = private_files.write_private_file(self.root, "data", b"data")
        private_files.set_private(data, mode=0o600)
        (self.root / "link").symlink_to("data")
        self.assertFalse(private_files.is_executable(self.root / "link"))
        self.assertFalse(private_files.is_executable(self.root, "link"))


class ReadOnly(unittest.TestCase):
    """The step before a refused removal is tried again."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.path = self.root / "kept"
        self.path.write_bytes(b"x")
        os.chmod(self.path, stat.S_IREAD)

    def test_the_owner_may_write_and_remove_the_file_again(self):
        private_files.clear_read_only(self.path)
        self.assertTrue(self.path.stat().st_mode & stat.S_IWRITE)
        self.path.unlink()

    @unittest.skipIf(os.name == "nt", "Windows has no mode bits")
    def test_nobody_else_gets_a_right(self):
        os.chmod(self.path, 0o444)
        private_files.clear_read_only(str(self.path))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o200)


class TemporaryNames(unittest.TestCase):
    """The layer's temporary names, files and folders, where ``tempfile`` would leave them or never refuse."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_a_temporary_file_is_made_in_the_folder_with_the_prefix_and_suffix(self):
        descriptor, path = private_files.make_temporary_file(self.root, prefix="before-", suffix=".after")
        try:
            os.write(descriptor, b"text")
        finally:
            os.close(descriptor)
        self.assertEqual(Path(path).parent, self.root)
        self.assertTrue(Path(path).name.startswith("before-"), path)
        self.assertTrue(Path(path).name.endswith(".after"), path)
        self.assertEqual(Path(path).read_bytes(), b"text")

    def test_a_temporary_folder_is_made_in_the_folder_with_the_prefix_and_suffix(self):
        path = Path(private_files.make_temporary_folder(self.root, prefix="before-", suffix=".after"))
        self.assertEqual(path.parent, self.root)
        self.assertTrue(path.name.startswith("before-"), path)
        self.assertTrue(path.name.endswith(".after"), path)
        self.assertTrue(path.is_dir())

    def test_a_temporary_folder_goes_when_the_block_ends(self):
        with private_files.temporary_folder(self.root, prefix="while-") as path:
            self.assertIsInstance(path, str)
            self.assertTrue(Path(path).is_dir())
            self.assertEqual(Path(path).parent, self.root)
        self.assertFalse(Path(path).exists())

    def test_a_temporary_file_can_be_written_and_read_again(self):
        with private_files.temporary_file(self.root) as stream:
            stream.write(b"text")
            stream.seek(0)
            self.assertEqual(stream.read(), b"text")

    @unittest.skipIf(os.name == "nt", "a refusal here is an access rule; TemporaryNamesOnWindows states it")
    def test_a_folder_that_refuses_new_names_refuses_at_once(self):
        refusing = self.root / "refusing"
        refusing.mkdir()
        refusing.chmod(0o500)
        self.addCleanup(refusing.chmod, 0o700)

        def enter_temporary_folder():
            with private_files.temporary_folder(refusing):
                pass

        makes = (("a file", lambda: private_files.make_temporary_file(refusing)),
                 ("a folder", lambda: private_files.make_temporary_folder(refusing)),
                 ("a closing file", lambda: private_files.temporary_file(refusing)),
                 ("a folder block", enter_temporary_folder))
        started = time.monotonic()
        for name, make in makes:
            with self.subTest(name):
                with self.assertRaises(PermissionError):
                    make()
        self.assertLess(time.monotonic() - started, 10.0, "a refusal must not be tried name after name")

class ChangeTime(unittest.TestCase):
    """The fact a cache uses to tell the old bytes from the new ones."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_it_moves_when_a_file_is_rewritten_with_its_old_time_put_back(self):
        path = self.root / "file"
        path.write_bytes(b"first")
        before = os.stat(path)
        first = private_files.changed_at(path)
        self.assertIsInstance(first, int)
        # The change time comes from a coarse clock on some file systems: a rewrite inside one step leaves it equal,
        # so wait until the clock has stepped past the file's own time before writing.
        probe = self.root / "tick"
        for _ in range(5000):
            probe.write_bytes(b"")
            if private_files.changed_at(probe) > first:
                break
            time.sleep(0.001)
        else:
            self.fail("the file system clock did not advance")
        path.write_bytes(b"other")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = os.stat(path)
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
        self.assertNotEqual(private_files.changed_at(path), first)

    def test_a_missing_file_is_refused(self):
        with self.assertRaises(FileNotFoundError):
            private_files.changed_at(self.root / "missing")

    @unittest.skipIf(os.name == "nt", "the change time is apart from st_ctime here; ChangeTime states it on Windows")
    def test_it_answers_the_stat_where_the_stat_holds_the_change_time(self):
        path = self.root / "file"
        path.write_bytes(b"first")
        self.assertEqual(private_files.changed_at(path), os.stat(path).st_ctime_ns)


class PrivateFiles(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        if os.name == "nt":
            # A temporary folder is made 0700 on Unix and inherits what its parent hands down on Windows.
            private_files.make_private_directory(self.root)

    def test_a_created_file_reads_back(self):
        path = private_files.write_private_file(self.root, "token", b"secret")
        self.assertEqual(path, self.root / "token")
        self.assertEqual(private_files.read_private_file(path), b"secret")

    def test_an_existing_file_is_never_replaced(self):
        private_files.write_private_file(self.root, "token", b"first")
        with self.assertRaises(FileExistsError):
            private_files.write_private_file(self.root, "token", b"second")
        self.assertEqual(private_files.read_private_file(self.root / "token"), b"first")

    def test_a_file_over_its_bound_is_refused(self):
        path = private_files.write_private_file(self.root, "token", b"0123456789")
        with self.assertRaises(PrivateFileError):
            private_files.read_private_file(path, max_bytes=5)

    def test_a_missing_directory_is_refused_and_can_be_created(self):
        missing = self.root / "later"
        with self.assertRaises(PrivateFileError):
            private_files.require_private_directory(missing)
        private_files.require_private_directory(missing, create=True)
        self.assertTrue(missing.is_dir())

    def test_a_relative_path_is_refused(self):
        with self.assertRaises(PrivateFileError):
            private_files.require_private_directory("relative")
        with self.assertRaises(PrivateFileError):
            private_files.read_private_file("relative")

    def test_a_name_may_not_hold_a_separator(self):
        with self.assertRaises(PrivateFileError):
            private_files.write_private_file(self.root, os.sep + "escape", b"x")

    def test_a_name_may_be_a_path_of_more_than_one_folder(self):
        """A caller that unpacks a tree names each file by its place in it, and the name reaches through the folders."""
        for name in ("Framework", "Framework/Versions"):
            private_files.open_child_folder(self.root, name, create=True).close()
        private_files.create_entry(self.root, "Framework/Versions/lib", b"code")
        self.assertEqual(private_files.read_private_file(self.root / "Framework" / "Versions" / "lib"), b"code")
        self.assertEqual(private_files.stat_entry(self.root, "Framework/Versions/lib").st_size, 4)
        self.assertEqual(private_files.list_entries(self.root / "Framework" / "Versions"), ["lib"])

    def test_a_link_where_a_file_belongs_is_the_systems_own_error(self):
        """A caller that reads a file through a folder catches ``OSError``; the no-follow open answers that on Unix, and
        this system's half answers the same error, so one handler serves both."""
        private_files.write_private_file(self.root, "token", b"secret")
        outside = Path(tempfile.mkdtemp()) / "outside"
        outside.write_bytes(b"not ours")
        self.addCleanup(shutil.rmtree, outside.parent, True)
        (self.root / "token").unlink()
        os.symlink(outside, self.root / "token")
        with self.assertRaises(OSError) as caught:
            private_files.open_read(self.root, "token")
        self.assertEqual(caught.exception.errno, errno.ELOOP)
        self.assertNotIsInstance(caught.exception, PrivateFileError)

    def test_the_folder_is_synced(self):
        private_files.write_private_file(self.root, "token", b"secret")
        private_files.fsync_directory(self.root)
        with self.assertRaises(OSError):
            private_files.fsync_directory(self.root / "missing")

    def test_a_link_is_not_followed(self):
        target = private_files.write_private_file(self.root, "target", b"secret")
        link = self.root / "link"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("This system does not let this user make a symbolic link")
        with self.assertRaises(PrivateFileError):
            private_files.read_private_file(link)

    @unittest.skipIf(os.name == "nt", "Windows has no mode bits")
    def test_a_world_readable_file_is_refused(self):
        path = private_files.write_private_file(self.root, "token", b"secret")
        os.chmod(path, 0o644)
        with self.assertRaises(PrivateFileError):
            private_files.read_private_file(path)

    @unittest.skipIf(os.name == "nt", "Windows has no mode bits")
    def test_a_shared_directory_is_refused(self):
        shared = self.root / "shared"
        shared.mkdir()
        os.chmod(shared, 0o755)
        with self.assertRaises(PrivateFileError):
            private_files.require_private_directory(shared)

    @unittest.skipIf(os.name == "nt", "Windows has no mode bits")
    def test_the_file_is_created_private(self):
        path = private_files.write_private_file(self.root, "token", b"secret")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), private_files.FILE_MODE)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), private_files.DIRECTORY_MODE)


class FolderOperations(unittest.TestCase):
    """The folder opened once and the operations inside it, as the feature files use them."""

    def setUp(self):
        self.parent = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.parent)
        self.folder = private_files.open_folder(self.parent / "preferences", create=True)
        self.addCleanup(self.folder.close)

    def test_the_folder_is_created_private(self):
        self.assertTrue((self.parent / "preferences").is_dir())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.parent / "preferences").stat().st_mode),
                             private_files.DIRECTORY_MODE)

    def test_the_name_no_longer_holds_the_folder_that_was_opened_after_a_swap(self):
        # What ``history_exports.names_directory`` asks of a folder it keeps: the opened folder keeps answering itself
        # wherever the name points now, and the name answers whatever was put there -- so the two differ, on every
        # system, and the caller reads "not the same folder".
        held = private_files.stat_folder(self.folder)
        (self.parent / "preferences").rename(self.parent / "moved")
        (self.parent / "preferences").mkdir()
        live = private_files.stat_folder(self.parent / "preferences")
        self.assertEqual((private_files.stat_folder(self.folder).st_dev, private_files.stat_folder(self.folder).st_ino),
                         (held.st_dev, held.st_ino))
        self.assertNotEqual((live.st_dev, live.st_ino), (held.st_dev, held.st_ino))

    def test_an_open_folder_can_be_made_private(self):
        os.chmod(self.parent / "preferences", 0o755)
        private_files.set_private(self.folder, mode=0o700)   # the feature files pass the opened folder
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.parent / "preferences").stat().st_mode), 0o700)

    def test_a_duplicated_folder_outlives_the_one_it_came_from(self):
        """A walk takes its own handle of a folder it was given, and closing it must leave the caller's alone."""
        first = private_files.open_folder(self.parent / "walked", create=True)
        private_files.create_entry(first, "token", b"secret")
        second = private_files.duplicate_folder(first)
        first.close()
        try:
            self.assertEqual(private_files.list_entries(second), ["token"])
            with os.fdopen(private_files.open_read(second, "token"), "rb") as stream:
                self.assertEqual(stream.read(), b"secret")
        finally:
            second.close()

    def test_a_created_file_reads_back_through_the_folder(self):
        private_files.create_entry(self.folder, "token", b"secret")
        descriptor = private_files.open_read(self.folder, "token")
        with os.fdopen(descriptor, "rb") as stream:
            self.assertEqual(stream.read(), b"secret")

    def test_an_existing_file_is_never_created_again(self):
        private_files.create_entry(self.folder, "token", b"first")
        with self.assertRaises(FileExistsError):
            private_files.create_entry(self.folder, "token", b"second")

    def test_a_replacement_swaps_the_content_and_leaves_no_temporary(self):
        private_files.create_entry(self.folder, "store", b"first")
        private_files.replace_entry(self.folder, "store", b"second", prefix=".store-")
        private_files.sync_folder(self.folder)
        descriptor = private_files.open_read(self.folder, "store")
        with os.fdopen(descriptor, "rb") as stream:
            self.assertEqual(stream.read(), b"second")
        self.assertEqual(private_files.list_entries(self.folder), ["store"])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.parent / "preferences" / "store").stat().st_mode),
                             private_files.FILE_MODE)

    def test_an_append_adds_to_the_file(self):
        private_files.create_entry(self.folder, "log", b"one\n")
        private_files.append_entry(self.folder, "log", b"two\n")
        descriptor = private_files.open_read(self.folder, "log")
        with os.fdopen(descriptor, "rb") as stream:
            self.assertEqual(stream.read(), b"one\ntwo\n")

    def test_a_missing_file_is_removed_without_an_error(self):
        private_files.remove_entry(self.folder, "missing", missing_ok=True)
        with self.assertRaises(FileNotFoundError):
            private_files.remove_entry(self.folder, "missing")
        private_files.create_entry(self.folder, "token", b"secret")
        private_files.remove_entry(self.folder, "token")
        self.assertEqual(private_files.list_entries(self.folder), [])

    def test_the_flags_of_a_file_opened_for_reading_come_from_the_layer(self):
        private_files.create_entry(self.folder, "token", b"secret")
        descriptor = os.open(str(self.parent / "preferences" / "token"), private_files.read_only_flags())
        with os.fdopen(descriptor, "rb") as stream:
            self.assertEqual(stream.read(), b"secret")
            self.assertFalse(os.get_inheritable(stream.fileno()))

    def test_a_file_opened_with_the_nonblocking_flag_keeps_its_bytes(self):
        """A reader that asks for no waiting is given the file's own bytes.

        On Windows the C runtime a descriptor belongs to would otherwise translate every line break and treat byte 26 as
        the end of the file."""
        data = b"one\r\ntwo\x1a\n"
        private_files.create_entry(self.folder, "token", data)
        descriptor = private_files.open_entry(self.folder, "token",
                                              os.O_RDONLY | private_files.nonblocking_file_flag())
        try:
            self.assertEqual(os.read(descriptor, len(data)), data)
        finally:
            os.close(descriptor)

    def test_a_file_opened_with_the_close_on_exec_flag_is_private_to_this_process(self):
        """Whatever a system calls the flag, the descriptor the layer hands out is not inherited and keeps its bytes."""
        data = b"one\r\ntwo\x1a\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | private_files.close_on_exec_flag()
        descriptor = private_files.open_entry(self.folder, "token", flags)
        try:
            self.assertFalse(os.get_inheritable(descriptor))
            self.assertEqual(os.write(descriptor, data), len(data))
        finally:
            os.close(descriptor)
        self.assertEqual((self.parent / "preferences" / "token").read_bytes(), data)

    @unittest.skipIf(os.name == "nt", "Windows has no file open that waits for the other end")
    def test_the_nonblocking_flag_opens_a_pipe_that_has_no_writer(self):
        os.mkfifo(self.parent / "preferences" / "pipe")
        descriptor = private_files.open_entry(self.folder, "pipe",
                                              os.O_RDONLY | private_files.nonblocking_file_flag())
        os.close(descriptor)

    def test_a_link_is_not_read_through(self):
        private_files.create_entry(self.folder, "target", b"secret")
        target = self.parent / "preferences" / "target"
        link = self.parent / "preferences" / "link"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("This system does not let this user make a symbolic link")
        with self.assertRaises((OSError, PrivateFileError)):
            private_files.open_read(self.folder, "link")

    @unittest.skipIf(os.name == "nt", "Windows has no mode bits")
    def test_privacy_of_a_file_is_reported_and_can_be_set(self):
        private_files.create_entry(self.folder, "token", b"secret")
        self.assertTrue(private_files.is_mine(private_files.stat_folder(self.folder)))
        self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(self.folder)))
        descriptor = private_files.open_read(self.folder, "token")
        try:
            info = os.fstat(descriptor)
            self.assertTrue(private_files.is_private_and_mine(info))
            self.assertEqual(private_files.mode_of(info), private_files.FILE_MODE)
            private_files.set_private(descriptor, mode=0o400)
            self.assertEqual(private_files.mode_of(os.fstat(descriptor)), 0o400)
        finally:
            os.close(descriptor)
        os.chmod(self.parent / "preferences", 0o755)
        self.assertTrue(private_files.is_mine(private_files.stat_folder(self.folder)))
        self.assertFalse(private_files.is_private_and_mine(private_files.stat_folder(self.folder)))

    def test_a_file_opened_for_writing_is_cut_back_and_for_appending_is_kept(self):
        with private_files.open_private_file(self.folder, "events.jsonl") as stream:
            stream.write(b"one\n")
        with private_files.open_private_file(self.folder, "events.jsonl", append=True) as stream:
            stream.write(b"two\n")
        descriptor = private_files.open_read(self.folder, "events.jsonl")
        with os.fdopen(descriptor, "rb") as stream:
            self.assertEqual(stream.read(), b"one\ntwo\n")
        with private_files.open_private_file(self.folder, "events.jsonl") as stream:
            stream.write(b"three\n")
        descriptor = private_files.open_read(self.folder, "events.jsonl")
        with os.fdopen(descriptor, "rb") as stream:
            self.assertEqual(stream.read(), b"three\n")

    @unittest.skipIf(os.name == "nt", "Windows has no mode bits")
    def test_a_file_opened_for_writing_is_private(self):
        with private_files.open_private_file(self.folder, "token"):
            pass
        descriptor = private_files.open_read(self.folder, "token")
        try:
            self.assertEqual(private_files.mode_of(os.fstat(descriptor)), private_files.FILE_MODE)
        finally:
            os.close(descriptor)

    def test_a_link_is_not_written_through(self):
        private_files.create_entry(self.folder, "target", b"secret")
        link = self.parent / "preferences" / "link"
        try:
            link.symlink_to(self.parent / "preferences" / "target")
        except (OSError, NotImplementedError):
            self.skipTest("This system does not let this user make a symbolic link")
        with self.assertRaises((OSError, PrivateFileError)):
            private_files.open_private_file(self.folder, "link")

    def test_a_folder_that_does_not_exist_cannot_be_opened(self):
        with self.assertRaises(FileNotFoundError):
            private_files.open_folder(self.parent / "gone")

    def test_the_user_name_is_not_empty(self):
        self.assertTrue(private_files.user_key())


class PositionalReadsAndWrites(unittest.TestCase):
    """Reading and writing at a named offset without moving where the caller's next read or write starts."""

    def setUp(self):
        self.parent = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.parent)
        self.folder = private_files.open_folder(self.parent / "archives", create=True)
        self.addCleanup(self.folder.close)
        self.path = self.parent / "archives" / "log"

    def opened(self, name, flags=os.O_RDONLY):
        private_files.create_entry(self.folder, name, b"0123456789")
        return private_files.open_entry(self.folder, name, flags)

    def test_a_read_at_an_offset_returns_the_bytes_there(self):
        descriptor = self.opened("log")
        try:
            self.assertEqual(private_files.read_at(descriptor, 3, 4), b"456")
            self.assertEqual(private_files.read_at(descriptor, 0, 4), b"")
        finally:
            os.close(descriptor)

    def test_a_read_that_reaches_the_end_is_short_and_one_past_it_is_empty(self):
        descriptor = self.opened("log")
        try:
            self.assertEqual(private_files.read_at(descriptor, 4, 8), b"89")
            self.assertEqual(private_files.read_at(descriptor, 4, 10), b"")
            self.assertEqual(private_files.read_at(descriptor, 4, 0), b"0123")
        finally:
            os.close(descriptor)

    def test_a_read_leaves_the_position_the_caller_was_reading_at(self):
        descriptor = self.opened("log")
        try:
            os.lseek(descriptor, 2, os.SEEK_SET)
            self.assertEqual(private_files.read_at(descriptor, 3, 6), b"678")
            self.assertEqual(os.lseek(descriptor, 0, os.SEEK_CUR), 2)
            self.assertEqual(os.read(descriptor, 2), b"23")
        finally:
            os.close(descriptor)

    def test_a_write_at_an_offset_writes_there_and_leaves_the_callers_position(self):
        descriptor = self.opened("log", os.O_RDWR)
        try:
            os.lseek(descriptor, 5, os.SEEK_SET)
            self.assertEqual(private_files.write_at(descriptor, b"abc", 2), 3)
            self.assertEqual(os.lseek(descriptor, 0, os.SEEK_CUR), 5)
            self.assertEqual(os.read(descriptor, 2), b"56")
        finally:
            os.close(descriptor)
        self.assertEqual(self.path.read_bytes(), b"01abc56789")

    def test_a_write_past_the_end_extends_the_file(self):
        descriptor = self.opened("log", os.O_RDWR)
        try:
            self.assertEqual(private_files.write_at(descriptor, memoryview(b"ab"), 12), 2)
        finally:
            os.close(descriptor)
        self.assertEqual(self.path.read_bytes(), b"0123456789\x00\x00ab")

    def test_a_negative_size_or_offset_is_refused_as_the_system_refuses_it(self):
        descriptor = self.opened("log", os.O_RDWR)
        try:
            with self.assertRaises(OSError):
                private_files.read_at(descriptor, -1, 0)
            with self.assertRaises(OSError):
                private_files.read_at(descriptor, 1, -1)
            with self.assertRaises(OSError):
                private_files.write_at(descriptor, b"x", -1)
            with self.assertRaises(OSError):
                private_files.write_at(descriptor, b"", -1)
        finally:
            os.close(descriptor)
        self.assertEqual(self.path.read_bytes(), b"0123456789")


class FoldersInsideTheFolder(unittest.TestCase):
    """Folders made, opened and removed inside the opened folder."""

    def setUp(self):
        self.parent = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.parent)
        self.folder = private_files.open_folder(self.parent, create=True)
        self.addCleanup(self.folder.close)

    def test_a_child_folder_is_made_opened_and_listed(self):
        private_files.make_folder(self.folder, "events")
        self.assertIn("events", private_files.list_entries(self.folder))
        child = private_files.open_child_folder(self.folder, "events")
        self.addCleanup(child.close)
        self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(child)))
        if os.name != "nt":
            self.assertEqual(private_files.mode_of(private_files.stat_entry(self.folder, "events")),
                             private_files.DIRECTORY_MODE)

    def test_a_child_folder_can_be_created_with_its_parent_opened(self):
        child = private_files.open_child_folder(self.folder, "questions", create=True)
        self.addCleanup(child.close)
        private_files.make_folder(child, "later")
        self.assertEqual(private_files.list_entries(child), ["later"])

    def test_a_made_folder_is_never_made_twice(self):
        private_files.make_folder(self.folder, "events")
        with self.assertRaises(FileExistsError):
            private_files.make_folder(self.folder, "events")

    def test_a_child_folder_that_does_not_exist_cannot_be_opened(self):
        with self.assertRaises(FileNotFoundError):
            private_files.open_child_folder(self.folder, "gone")

    def test_a_folder_is_removed_and_a_missing_one_kept_quiet(self):
        private_files.make_folder(self.folder, "events")
        private_files.remove_folder(self.folder, "events")
        self.assertEqual(private_files.list_entries(self.folder), [])
        private_files.remove_folder(self.folder, "events", missing_ok=True)
        with self.assertRaises(FileNotFoundError):
            private_files.remove_folder(self.folder, "events")

    def test_a_tree_is_removed_with_what_it_holds(self):
        scratch = private_files.open_child_folder(self.folder, "scratch", create=True)
        self.addCleanup(scratch.close)
        private_files.create_entry(scratch, "file", b"data")
        private_files.remove_tree(self.folder, "scratch")
        self.assertEqual(private_files.list_entries(self.folder), [])
        private_files.remove_tree(self.folder, "scratch", ignore_errors=True)
        with self.assertRaises(FileNotFoundError):
            private_files.remove_tree(self.folder, "scratch")

    def test_a_stat_of_a_name_does_not_follow_it(self):
        private_files.create_entry(self.folder, "token", b"secret")
        self.assertTrue(private_files.is_mine(private_files.stat_entry(self.folder, "token")))
        with self.assertRaises(FileNotFoundError):
            private_files.stat_entry(self.folder, "gone")


class EntriesAreLinkedRenamedAndOpened(unittest.TestCase):
    """The operations a caller that publishes a staged file needs."""

    def setUp(self):
        self.parent = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.parent)
        self.folder = private_files.open_folder(self.parent, create=True)
        self.addCleanup(self.folder.close)

    def read(self, name):
        descriptor = private_files.open_read(self.folder, name)
        with os.fdopen(descriptor, "rb") as stream:
            return stream.read()

    @unittest.skipIf(os.name == "nt", "the first Windows version links the entry it is given")
    def test_a_link_is_followed_when_the_caller_asks(self):
        private_files.create_entry(self.folder, "target", b"secret")
        link = self.parent / "link"
        try:
            private_files.make_link(self.parent / "target", link)
        except (OSError, NotImplementedError):
            self.skipTest("This system does not let this user make a symbolic link")
        private_files.link_entry(self.folder, "link", "published", follow_symlinks=True)
        self.assertEqual(self.read("published"), b"secret")
        self.assertFalse(stat.S_ISLNK(private_files.stat_entry(self.folder, "published").st_mode))

    def test_a_file_is_linked_and_the_link_is_never_replaced(self):
        private_files.create_entry(self.folder, "staged", b"secret")
        private_files.link_entry(self.folder, "staged", "published")
        self.assertEqual(self.read("published"), b"secret")
        with self.assertRaises(FileExistsError):
            private_files.link_entry(self.folder, "staged", "published")

    def test_a_file_is_linked_into_another_folder(self):
        receipts = private_files.open_child_folder(self.folder, "receipts", create=True)
        self.addCleanup(receipts.close)
        private_files.create_entry(receipts, "staged", b"secret")
        private_files.link_entry(receipts, "staged", "published", target_folder=self.folder)
        self.assertEqual(self.read("published"), b"secret")

    def test_a_file_is_renamed(self):
        private_files.create_entry(self.folder, "staged", b"secret")
        private_files.rename_entry(self.folder, "staged", "published")
        self.assertEqual(self.read("published"), b"secret")
        self.assertEqual(private_files.list_entries(self.folder), ["published"])

    def test_a_rename_replaces_the_name_it_is_given(self):
        private_files.create_entry(self.folder, "staged", b"new")
        private_files.create_entry(self.folder, "published", b"old")
        private_files.rename_entry(self.folder, "staged", "published")
        self.assertEqual(self.read("published"), b"new")
        self.assertEqual(private_files.list_entries(self.folder), ["published"])

    def test_a_name_is_opened_with_the_callers_own_flags(self):
        private_files.create_entry(self.folder, "log", b"first")
        descriptor = private_files.open_entry(self.folder, "log", os.O_RDWR | os.O_APPEND)
        try:
            os.write(descriptor, b"\nsecond")
        finally:
            os.close(descriptor)
        self.assertEqual(self.read("log"), b"first\nsecond")

    def test_a_name_is_opened_or_refused_by_the_system(self):
        private_files.create_entry(self.folder, "token", b"secret")
        with self.assertRaises(FileExistsError):
            private_files.open_entry(self.folder, "token", os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with self.assertRaises(FileNotFoundError):
            private_files.open_entry(self.folder, "gone", os.O_RDONLY)

    def test_a_missing_file_is_made_and_a_present_one_kept(self):
        private_files.ensure_entry(self.folder, "capture-index.sqlite3")
        self.assertEqual(private_files.list_entries(self.folder), ["capture-index.sqlite3"])
        private_files.replace_entry(self.folder, "capture-index.sqlite3", b"kept")
        private_files.ensure_entry(self.folder, "capture-index.sqlite3")
        self.assertEqual(self.read("capture-index.sqlite3"), b"kept")
        if os.name != "nt":
            self.assertEqual(private_files.mode_of(private_files.stat_entry(self.folder, "capture-index.sqlite3")),
                             private_files.FILE_MODE)

    def test_the_owner_of_a_stat_is_reported(self):
        private_files.create_entry(self.folder, "token", b"secret")
        private_files.create_entry(self.folder, "other", b"secret")
        token = private_files.stat_entry(self.folder, "token")
        expected = helpers.user_sid() if os.name == "nt" else token.st_uid
        self.assertEqual(private_files.owner_of(token), expected)
        self.assertEqual(private_files.owner_of(token), private_files.owner_of(private_files.stat_entry(self.folder, "other")))

    def link(self, link, target):
        try:
            private_files.make_link(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("This system does not let this user make a symbolic link")

    def test_a_link_is_made_and_read_back(self):
        target = self.parent / "dataset"
        target.mkdir()
        link = self.parent / "binding"
        self.link(link, target)
        self.assertEqual(private_files.read_link(link), str(target))

    def test_a_name_is_not_linked_twice(self):
        target = self.parent / "dataset"
        target.mkdir()
        link = self.parent / "binding"
        self.link(link, target)
        with self.assertRaises(FileExistsError):
            private_files.make_link(target, link)

    def test_a_link_inside_an_open_folder_stays_there_when_another_folder_takes_its_path(self):
        place, moved = self.parent / "place", self.parent / "moved"
        place.mkdir()
        opened = private_files.open_folder(place)
        self.addCleanup(opened.close)
        try:
            place.rename(moved)
            place.mkdir()
            private_files.make_link("target", "link", folder=opened)
        except (OSError, NotImplementedError):
            self.skipTest("This system makes no link inside an open folder")
        self.assertEqual(private_files.read_link(moved / "link"), "target")
        self.assertEqual(list(place.iterdir()), [])

    def test_a_link_is_replaced_by_another_one(self):
        """``current`` names the build in use; a new install moves it to the new build in one step."""
        for name in ("build-1", "build-2"):
            (self.parent / name).mkdir()
        link = self.parent / "current"
        self.link(link, "build-1")
        private_files.replace_link("build-2", link)
        self.assertEqual(private_files.read_link(link), "build-2")
        self.assertEqual([path.name for path in self.parent.iterdir() if path.name.startswith(".")], [])


if __name__ == "__main__":
    unittest.main()

class FolderTree(unittest.TestCase):
    """Walking a tree and streaming a file through the folder, as the instruction sources and the Chrome install do."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "docs").mkdir(mode=private_files.DIRECTORY_MODE)
        if os.name == "nt":
            private_files.make_private_directory(self.root / "docs")
        (self.root / "docs" / "one.md").write_text("hello")
        (self.root / "docs" / "sub").mkdir()
        (self.root / "docs" / "sub" / "two.md").write_text("world")

    def test_a_folder_inside_an_opened_folder_is_opened_by_name(self):
        folder = private_files.open_folder(self.root)
        self.addCleanup(folder.close)
        docs = private_files.open_folder(folder, "docs")
        self.addCleanup(docs.close)
        self.assertEqual(sorted(private_files.list_entries(docs)), ["one.md", "sub"])
        if os.name == "nt":
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(docs)))
            rules = helpers.access_rules(self.root / "docs")
            self.assertEqual(rules["owner"], helpers.user_sid())
            self.assertTrue(rules["protected"])
            self.assertLessEqual({sid for sid, _mask, _type, _flags in rules["entries"]},
                                 {helpers.user_sid(), helpers.SYSTEM_SID, helpers.ADMINISTRATORS_SID})
        else:
            self.assertEqual(private_files.mode_of(private_files.stat_folder(docs)) & 0o777,
                             private_files.DIRECTORY_MODE)

    def test_a_link_is_neither_entered_nor_statted_as_its_target(self):
        (self.root / "docs" / "link").symlink_to(self.root / "docs" / "one.md")
        folder = private_files.open_folder(self.root)
        self.addCleanup(folder.close)
        docs = private_files.open_folder(folder, "docs")
        self.addCleanup(docs.close)
        self.assertTrue(stat.S_ISLNK(private_files.stat_entry(docs, "link").st_mode))
        # Unix lets the system refuse the link, Windows the layer, so both answers are the same refusal to a caller.
        with self.assertRaises((OSError, PrivateFileError)):
            private_files.open_read(docs, "link")
        with self.assertRaises((OSError, PrivateFileError)):
            private_files.open_folder(docs, "link")

    def test_a_file_is_created_for_streaming_and_never_replaced(self):
        folder = private_files.open_folder(self.root)
        self.addCleanup(folder.close)
        descriptor = private_files.create_file(folder, "member", mode=private_files.FILE_MODE)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(b"first")
        with self.assertRaises(FileExistsError):
            private_files.create_file(folder, "member")
        self.assertEqual((self.root / "member").read_bytes(), b"first")

    def test_a_pipe_is_opened_without_waiting_for_a_writer(self):
        if os.name == "nt":
            self.skipTest("this system has no non-blocking read of a pipe")
        os.mkfifo(self.root / "pipe")
        folder = private_files.open_folder(self.root)
        self.addCleanup(folder.close)
        descriptor = private_files.open_read(folder, "pipe", nonblock=True)
        try:
            self.assertEqual(os.read(descriptor, 1), b"")      # no writer: the open did not wait, and nothing is read
        finally:
            os.close(descriptor)

    def test_a_link_is_made_and_read_back(self):
        folder = private_files.open_folder(self.root)
        self.addCleanup(folder.close)
        private_files.make_link("one.md", self.root / "shortcut")
        self.assertEqual(private_files.read_link(self.root / "shortcut"), "one.md")
        with self.assertRaises(FileExistsError):
            private_files.make_link("sub", self.root / "shortcut")
        # Linux gives every link the mode 777; a Mac gives a new link the bits the umask leaves.
        made = 0o777 if sys.platform.startswith("linux") else stat.S_IMODE(os.lstat(self.root / "shortcut").st_mode)
        self.assertEqual(private_files.mode_of(private_files.stat_entry(folder, "shortcut"), mask=0o777), made & 0o777)

    def test_a_link_inside_the_folder_is_read(self):
        try:
            (self.root / "docs" / "shortcut").symlink_to("one.md")
        except (OSError, NotImplementedError):
            self.skipTest("This system does not let this user make a symbolic link")
        folder = private_files.open_folder(self.root)
        self.addCleanup(folder.close)
        docs = private_files.open_child_folder(folder, "docs")
        self.addCleanup(docs.close)
        self.assertEqual(private_files.read_link(docs, "shortcut"), "one.md")
        with self.assertRaises(FileNotFoundError):
            private_files.read_link(docs, "gone")

    def test_a_root_that_is_a_link_is_opened_only_when_the_caller_asks(self):
        link = self.root / "current"
        try:
            link.symlink_to(self.root / "docs", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("This system does not let this user make a symbolic link")
        with self.assertRaises((OSError, PrivateFileError)):
            private_files.open_folder(link)
        folder = private_files.open_folder(link, follow_link=True)
        self.addCleanup(folder.close)
        self.assertEqual(sorted(private_files.list_entries(folder)), ["one.md", "sub"])


class TheMaskInUse(unittest.TestCase):
    """A block in which another library creates files this code never opens."""



class CreatingPrivateFolders(unittest.TestCase):
    """Making a run folder private, as the Context pipeline and its call receipts do."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    @unittest.skipIf(os.name == "nt", "Windows has no mask")
    def test_what_is_created_inside_the_block_is_private_and_the_mask_returns(self):
        previous = os.umask(0o022)
        try:
            with private_files.private_umask():
                (self.root / "inside").mkdir()
            (self.root / "after").mkdir()
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE((self.root / "inside").stat().st_mode), private_files.DIRECTORY_MODE)
        self.assertEqual(stat.S_IMODE((self.root / "after").stat().st_mode), 0o755)

    @unittest.skipIf(os.name == "nt", "Windows has no mask")
    def test_the_mask_returns_when_the_block_fails(self):
        previous = os.umask(0o022)
        try:
            with self.assertRaises(RuntimeError):
                with private_files.private_umask():
                    raise RuntimeError("the block stopped")
            (self.root / "after").mkdir()
            self.assertEqual(stat.S_IMODE((self.root / "after").stat().st_mode), 0o755)
        finally:
            os.umask(previous)

    def test_the_block_passes_a_value_through(self):
        with private_files.private_umask() as value:
            self.assertIsNone(value)


    def test_a_folder_and_its_parents_are_created_private(self):
        path = private_files.make_private_directory(self.root / "runs" / "event", parents=True)
        self.assertEqual(path, self.root / "runs" / "event")
        self.assertTrue(path.is_dir())
        if os.name != "nt":
            self.assertEqual(private_files.mode_of(path.stat()), private_files.DIRECTORY_MODE)

    def test_an_existing_folder_is_kept_and_made_private(self):
        path = self.root / "calls"
        path.mkdir()
        if os.name != "nt":
            os.chmod(path, 0o755)
        self.assertEqual(private_files.make_private_directory(path), path)
        if os.name != "nt":
            self.assertEqual(private_files.mode_of(path.stat()), private_files.DIRECTORY_MODE)

    def test_a_closed_folder_is_opened_for_its_owner_and_can_be_emptied(self):
        closed = self.root / "closed"
        closed.mkdir()
        (closed / "held").write_text("held")
        closed.chmod(0o555)
        private_files.reopen_folder(closed)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(closed.stat().st_mode), private_files.DIRECTORY_MODE)
        (closed / "held").unlink()
        closed.rmdir()

    def test_a_missing_parent_is_not_created_unless_asked(self):
        with self.assertRaises(FileNotFoundError):
            private_files.make_private_directory(self.root / "gone" / "calls")

    def test_a_file_where_the_folder_belongs_is_refused(self):
        path = self.root / "file"
        path.write_text("x")
        with self.assertRaises(FileExistsError):
            private_files.make_private_directory(path)

    @unittest.skipIf(os.name == "nt", "A Windows stat names no owner number")
    def test_the_owner_of_a_folder_is_this_user(self):
        self.assertEqual(private_files.ownership_of(private_files.stat_folder(self.root))[0], os.getuid())


class RenamingWithoutReplacing(unittest.TestCase):
    """Publishing a staged folder: the new name is taken only when it is still absent."""

    def setUp(self):
        self.parent = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.parent)
        self.staging = private_files.open_folder(self.parent / "staging", create=True)
        self.addCleanup(self.staging.close)
        self.destination = private_files.open_folder(self.parent / "destination", create=True)
        self.addCleanup(self.destination.close)

    def test_a_staged_folder_takes_its_name(self):
        private_files.make_folder(self.staging, "receipt-1")
        private_files.rename_entry_exclusive(self.staging, "receipt-1", "published", target_folder=self.destination)
        self.assertEqual(private_files.list_entries(self.staging), [])
        self.assertEqual(private_files.list_entries(self.destination), ["published"])

    def test_an_existing_name_is_refused_and_nothing_moves(self):
        private_files.make_folder(self.staging, "receipt-1")
        private_files.make_folder(self.destination, "published")
        with self.assertRaises(FileExistsError):
            private_files.rename_entry_exclusive(self.staging, "receipt-1", "published",
                                                 target_folder=self.destination)
        self.assertEqual(private_files.list_entries(self.staging), ["receipt-1"])
        self.assertEqual(private_files.list_entries(self.destination), ["published"])

    def test_a_name_that_does_not_exist_cannot_be_renamed(self):
        with self.assertRaises(FileNotFoundError):
            private_files.rename_entry_exclusive(self.staging, "gone", "published",
                                                 target_folder=self.destination)
