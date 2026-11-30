"""Private files on Windows, tried with the tricks this system offers.

These tests state what the layer must do on Windows. They run on Windows only: on Linux and macOS the contract tests
of ``test_private_files.py`` run, and the tricks below either do not exist there or are ordinary files.

The tricks: a symbolic link, a junction and a hard link in place of a file or a folder; a file another program holds
open during a replacement and a removal; a path longer than the old 260 character limit; the reserved device names; a
name with a trailing dot or space; an alternate data stream; the same name in another case; the short 8.3 name; access
rules that let another account read a file; rules inherited from the parent folder.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest import mock

from qorqut_system import private_files
from qorqut_system.errors import PrivateFileError

import windows_helpers as helpers

REFUSED = (PrivateFileError, OSError, ValueError)


@unittest.skipUnless(helpers.WINDOWS, "these are the tricks of the Windows file system")
class WindowsTestCase(unittest.TestCase):
    """A private folder of this test, opened once, with a temporary folder above it."""

    def setUp(self):
        self.parent = Path(tempfile.mkdtemp(prefix="qorqut-private-"))
        self.addCleanup(shutil.rmtree, self.parent, True)
        private_files.make_private_directory(self.parent)
        self.path = self.parent / "store"
        self.folder = private_files.open_folder(self.path, create=True)
        self.addCleanup(self.folder.close)

    def read(self, name, folder=None):
        descriptor = private_files.open_read(folder or self.folder, name)
        with os.fdopen(descriptor, "rb") as stream:
            return stream.read()

    def link(self, link, target, *, directory=False):
        try:
            os.symlink(target, link, target_is_directory=directory)
        except (OSError, NotImplementedError):
            self.skipTest("this account may not make a symbolic link on this machine")


class LinksInPlaceOfFilesAndFolders(WindowsTestCase):
    """A link or a junction where a private file or folder belongs is never followed."""

    def test_a_link_in_place_of_a_file_is_not_read(self):
        outside = self.parent / "outside.txt"
        outside.write_bytes(b"not ours")
        private_files.write_private_file(self.path, "token", b"secret")
        (self.path / "token").unlink()
        self.link(self.path / "token", outside)
        with self.assertRaises(REFUSED):
            private_files.open_read(self.folder, "token")
        with self.assertRaises(REFUSED):
            private_files.read_private_file(self.path / "token")
        with self.assertRaises(REFUSED):
            private_files.open_private_file(self.folder, "token")
        with self.assertRaises(OSError) as caught:                       # the error Unix's no-follow open gives
            private_files.open_read(self.folder, "token")
        self.assertEqual(caught.exception.errno, errno.ELOOP)
        self.assertNotIsInstance(caught.exception, PrivateFileError)
        self.assertFalse(private_files.is_private(private_files.stat_entry(self.folder, "token")))

    def test_a_link_in_place_of_a_file_is_not_written_over(self):
        outside = self.parent / "outside.txt"
        outside.write_bytes(b"not ours")
        self.link(self.path / "shortcut", outside)
        with self.assertRaises(REFUSED):
            private_files.create_entry(self.folder, "shortcut", b"other")
        self.assertEqual(outside.read_bytes(), b"not ours")

    def test_a_junction_in_place_of_a_folder_is_not_entered(self):
        outside = self.parent / "outside"
        outside.mkdir()
        if not helpers.make_junction(self.path / "entry", outside):
            self.skipTest("this machine does not let this account make a junction")
        for call in (lambda: private_files.open_child_folder(self.folder, "entry"),
                     lambda: private_files.open_child_folder(self.folder, "entry", create=True),
                     lambda: private_files.open_folder(self.folder, "entry"),
                     lambda: private_files.require_private_directory(self.path / "entry")):
            with self.subTest(call=call), self.assertRaises(REFUSED):
                call()
        self.assertFalse(private_files.is_private(private_files.stat_entry(self.folder, "entry")))

    def test_a_hard_link_in_place_of_a_file_is_the_same_file(self):
        private_files.write_private_file(self.path, "store.json", b'{"kept": true}')
        try:
            os.link(self.path / "store.json", self.path / "copy.json")
        except OSError:
            self.skipTest("this volume does not allow another name for the same file")
        self.assertEqual(helpers.file_identity(self.path / "store.json"),
                         helpers.file_identity(self.path / "copy.json"))
        self.assertEqual(self.read("copy.json"), b'{"kept": true}')
        self.assertTrue(private_files.is_private_and_mine(private_files.stat_entry(self.folder, "copy.json")))

    def test_the_opened_folder_stays_the_folder_that_was_opened(self):
        private_files.create_entry(self.folder, "before", b"one")
        outside = Path(tempfile.mkdtemp(prefix="qorqut-outside-"))
        self.addCleanup(shutil.rmtree, outside, True)
        shutil.rmtree(self.path)
        if not helpers.make_junction(self.path, outside):
            self.skipTest("this machine does not let this account make a junction")
        for call in (lambda: private_files.create_entry(self.folder, "after", b"two"),
                     lambda: private_files.open_read(self.folder, "before"),
                     lambda: private_files.list_entries(self.folder)):
            try:
                call()
            except REFUSED:
                pass
        self.assertEqual(sorted(entry.name for entry in outside.iterdir()), [])


class ReplacingALinkToAFolder(WindowsTestCase):
    """``<client>-current`` names the version folder through a link that a new install replaces with another link.

    What ``agent_cli_install._point_current`` does: make the new link beside the old one, rename it over the old one,
    then remove the folder the old link named. Which of those calls this system refuses is what the run says; the plain
    ``os.replace`` half stays until the run shows whether the rename through the link's own handle is allowed."""

    def builds(self):
        """Two version folders and a ``current`` link that names the first, as an installed build leaves them."""
        first, second = self.parent / "build-1", self.parent / "build-2"
        for folder, body in ((first, b"1"), (second, b"2")):
            folder.mkdir()
            (folder / "program").write_bytes(body)
        link = self.parent / "current"
        try:
            private_files.make_link("build-1", link)
        except OSError:
            self.skipTest("this account may not make a symbolic link on this machine")
        return first, second, link

    def test_os_replace_refuses_to_replace_a_link_that_names_a_folder(self):
        """What the operation has to work around: measured here, kept as the statement of the refusal."""
        first, _second, link = self.builds()
        fresh = self.parent / ".current-fresh"
        private_files.make_link("build-2", fresh)
        with self.assertRaises(PermissionError):
            os.replace(fresh, link)
        self.assertEqual(os.readlink(link), "build-1")
        os.unlink(fresh)
        shutil.rmtree(first)                                          # and the folder it named can go
        self.assertFalse(first.exists())

    def test_a_folder_on_the_name_is_refused_as_the_rename_refuses_it_on_unix(self):
        """``replace_link`` promises a link for a link; a real folder is left to the refusal Unix gives."""
        _first, _second, link = self.builds()
        os.unlink(link)
        link.mkdir()
        with self.assertRaises(IsADirectoryError):
            private_files.replace_link("build-2", link)
        self.assertTrue(link.is_dir())
        self.assertEqual([entry.name for entry in self.parent.iterdir() if entry.name.startswith(".")], [])

    def describe(self, parent):
        """Every name in the folder with what it is: a link's target, a folder or a file."""
        lines = []
        for entry in os.scandir(parent):
            path = Path(parent) / entry.name
            lines.append((entry.name, os.readlink(path) if os.path.islink(path)
                          else "folder" if entry.is_dir() else "file"))
        return sorted(lines)

    def fresh(self):
        """Two builds and the current link, in a folder of their own."""
        parent = Path(tempfile.mkdtemp(dir=self.parent))
        self.addCleanup(shutil.rmtree, parent, True)
        for folder in ("build-1", "build-2"):
            (parent / folder).mkdir()
        try:
            private_files.make_link("build-1", parent / "current")
            private_files.make_link("build-2", parent / "fresh")
        except OSError:
            self.skipTest("this account may not make a symbolic link on this machine")
        return parent

    def test_what_each_way_of_moving_a_link_does_in_the_folder(self):
        """Kept so the run's log says it: every way of replacing a link that names a folder, and what each left.

        Run 21: `replace_link` left the old link in place and raised nothing."""
        from qorqut_system import private_files_windows
        lines = []

        def outcome(action):
            try:
                action()
                return "returned"
            except OSError as error:
                return f"raised {type(error).__name__} winerror={getattr(error, 'winerror', None)}"

        for label, name in (("handle rename, plain source", "fresh"),
                            ("handle rename, source named as replace_link names it", ".current-0123456789abcdef")):
            parent = self.fresh()
            source = parent / name
            if name != "fresh":
                private_files.make_link("build-2", source)
            lines.append(f"{label}: {outcome(lambda: private_files_windows._rename_link_over(source, parent / 'current'))}; "
                         f"left {self.describe(parent)}")
        parent = self.fresh()
        lines.append(f"os.replace over the link: {outcome(lambda: os.replace(parent / 'fresh', parent / 'current'))}; "
                     f"left {self.describe(parent)}")
        parent = self.fresh()
        aside = outcome(lambda: os.replace(parent / "current", parent / "aside"))
        into = outcome(lambda: os.replace(parent / "fresh", parent / "current"))
        lines.append(f"old link aside: {aside}; new link in: {into}; left {self.describe(parent)}")
        self.fail(" | ".join(lines))

    def builds_in(self, parent):
        """Two builds and the current link, in the folder given."""
        for folder in ("build-1", "build-2"):
            (parent / folder).mkdir()
        try:
            private_files.make_link("build-1", parent / "current")
        except OSError:
            self.skipTest("this account may not make a symbolic link on this machine")
        return parent / "current"

    def test_what_replace_link_itself_does(self):
        """Kept for the run's log: what ``replace_link`` calls, and what the folder holds before and after.

        Run 25: every way of moving a link worked when this test called it, and ``replace_link`` still left the old
        link. This records the state it starts from, each handle rename it makes, and both listings, in the two folder
        shapes involved: a folder of its own, and the test's own folder (which is the shape ``builds`` uses)."""
        from qorqut_system import private_files_windows
        lines = []
        for label, parent in (("a folder of its own", Path(tempfile.mkdtemp(dir=self.parent))),
                              ("the test's own folder", self.parent)):
            link = self.builds_in(parent)
            state = (os.path.lexists(link), os.path.islink(link), os.path.isdir(link), os.readlink(link))
            before = self.describe(parent)
            calls = []
            real = private_files_windows._rename_link_over

            def recorder(source, target, parent=parent, calls=calls, real=real):
                entry = self.describe(parent)
                try:
                    real(source, target)
                except BaseException as error:
                    calls.append(f"{Path(source).name} -> {Path(target).name} raised {type(error).__name__}; "
                                 f"at entry {entry}; now {self.describe(parent)}")
                    raise
                calls.append(f"{Path(source).name} -> {Path(target).name} returned; "
                             f"at entry {entry}; now {self.describe(parent)}")
            with mock.patch.object(private_files_windows, "_rename_link_over", recorder):
                try:
                    private_files.replace_link("build-2", link)
                    outcome = "returned"
                except BaseException as error:
                    outcome = f"raised {type(error).__name__}: {error}"
            lines.append(f"{label}: replace_link {outcome}; link was (lexists, islink, isdir, target) {state}; "
                         f"before {before}; calls {calls}; after {self.describe(parent)}")
        self.fail(" | ".join(lines))

    def test_the_rename_through_the_link_handle_replaces_a_link_to_a_folder(self):
        """The atomic form ``replace_link`` tries first; the run's log says whether this system allows it."""
        _first, _second, link = self.builds()
        fresh = self.parent / "fresh"
        private_files.make_link("build-2", fresh)
        from qorqut_system import private_files_windows
        private_files_windows._rename_link_over(fresh, link)
        self.assertEqual(os.readlink(link), "build-2")
        self.assertEqual((link / "program").read_bytes(), b"2")

    def test_the_operation_replaces_the_link_and_the_old_folder_can_go(self):
        first, _second, link = self.builds()
        private_files.replace_link("build-2", link)
        self.assertEqual(os.readlink(link), "build-2")
        self.assertEqual((link / "program").read_bytes(), b"2")
        self.assertEqual([path.name for path in self.parent.iterdir() if path.name.startswith(".")], [])
        shutil.rmtree(first)                                          # _prune, without ignore_errors
        self.assertFalse(first.exists())

    def test_the_operation_falls_back_when_the_handle_rename_is_refused(self):
        _first, _second, link = self.builds()
        from qorqut_system import private_files_windows
        with mock.patch.object(private_files_windows, "_rename_link_over",
                               side_effect=PermissionError(5, "Access is denied")):
            private_files.replace_link("build-2", link)
        self.assertEqual(os.readlink(link), "build-2")
        self.assertEqual([path.name for path in self.parent.iterdir() if path.name.startswith(".")], [])


class ChangeTime(WindowsTestCase):
    """``st_ctime`` is the creation time here, so the change time is read through the file's own handle."""

    def test_the_creation_time_stays_and_the_change_time_moves(self):
        path = self.parent / "file"
        path.write_bytes(b"first")
        before = os.stat(path)
        first = private_files.changed_at(path)
        # The change time comes from a coarse clock: a rewrite inside one step leaves it equal, so wait until the
        # clock has stepped past this file's own time before writing.
        probe = self.parent / "tick"
        for _ in range(5000):
            probe.write_bytes(b"")
            if private_files.changed_at(probe) > first:
                break
            time.sleep(0.001)
        else:
            self.fail("the file system clock did not advance")
        path.write_bytes(b"other")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(os.stat(path).st_ctime_ns, before.st_ctime_ns)   # the creation time, unchanged
        self.assertNotEqual(private_files.changed_at(path), first)        # the change time, moved

    def test_the_change_time_of_an_entry_and_of_an_open_file_agree(self):
        path = self.parent / "file"
        path.write_bytes(b"first")
        descriptor = private_files.open_read(self.parent, "file")
        try:
            self.assertEqual(private_files.changed_at(self.parent, "file"), private_files.changed_at(descriptor))
        finally:
            os.close(descriptor)


class AFileAnotherProgramHolds(WindowsTestCase):
    """Another program may hold a file open for a moment while it is replaced or removed."""

    def test_a_replacement_waits_for_another_program(self):
        private_files.create_entry(self.folder, "store.json", b"old")
        holder = helpers.hold_open(self.path / "store.json", 0.4)
        self.addCleanup(helpers.close_child, holder)
        private_files.replace_entry(self.folder, "store.json", b"new")
        self.assertEqual(self.read("store.json"), b"new")

    def test_a_removal_of_a_held_file_fails_and_works_once_it_is_let_go(self):
        private_files.create_entry(self.folder, "store.json", b"old")
        holder = helpers.hold_open(self.path / "store.json", 1.0)
        try:
            with self.assertRaises(OSError):
                private_files.remove_entry(self.folder, "store.json")
            self.assertTrue((self.path / "store.json").is_file())
        finally:
            helpers.close_child(holder)
        private_files.remove_entry(self.folder, "store.json")
        self.assertEqual(private_files.list_entries(self.folder), [])

    def test_a_temporary_file_of_a_failed_replacement_is_not_left_behind(self):
        private_files.make_folder(self.folder, "store.json")
        with self.assertRaises(OSError):
            private_files.replace_entry(self.folder, "store.json", b"new")
        self.assertEqual(sorted(private_files.list_entries(self.folder)), ["store.json"])


class LongPaths(WindowsTestCase):
    """A path longer than the 260 characters older Windows versions allowed."""

    def test_a_folder_tree_deeper_than_the_old_limit_is_used(self):
        name = "a" * 24
        child = self.folder
        for _ in range(12):
            child = private_files.open_child_folder(child, name, create=True)
            self.addCleanup(child.close)
        deepest = self.path / os.sep.join([name] * 12)
        self.assertGreater(len(str(deepest / "token")), 260)
        private_files.create_entry(child, "token", b"deep")
        self.assertEqual(self.read("token", child), b"deep")
        self.assertIn("token", private_files.list_entries(child))
        self.assertEqual(private_files.read_private_file(deepest / "token"), b"deep")
        private_files.remove_tree(self.folder, name)
        self.assertEqual(private_files.list_entries(self.folder), [])


class NamesTheFileSystemRewrites(WindowsTestCase):
    """Names Windows reads as something else are refused, never quietly rewritten into another name."""

    def test_a_device_name_is_refused(self):
        for name in ("CON", "NUL", "AUX", "COM1", "LPT1", "NUL.txt", "con"):
            with self.subTest(name=name), self.assertRaises(REFUSED):
                private_files.create_entry(self.folder, name, b"x")
            with self.subTest(name=name, reading=True), self.assertRaises(REFUSED):
                private_files.read_private_file(self.path / name)
        self.assertEqual(private_files.list_entries(self.folder), [])

    def test_a_trailing_dot_or_space_is_not_the_same_name(self):
        private_files.create_entry(self.folder, "store", b"secret")
        for name in ("store.", "store ", "store. ", " store"):
            with self.subTest(name=name), self.assertRaises(REFUSED):
                descriptor = private_files.open_read(self.folder, name)
                os.close(descriptor)
        with self.assertRaises(REFUSED):
            private_files.create_entry(self.folder, "other.", b"x")
        self.assertEqual(self.read("store"), b"secret")

    def test_a_stream_name_is_refused(self):
        for name in ("store:hidden", "store:stream:$DATA", ":stream"):
            with self.subTest(name=name), self.assertRaises(REFUSED):
                private_files.create_entry(self.folder, name, b"x")
        private_files.create_entry(self.folder, "store", b"visible")
        for name in ("store:hidden", "store:$DATA"):
            with self.subTest(name=name, reading=True), self.assertRaises(REFUSED):
                descriptor = private_files.open_read(self.folder, name)
                os.close(descriptor)
        self.assertEqual(private_files.list_entries(self.folder), ["store"])

    def test_a_name_in_another_case_is_not_opened(self):
        private_files.create_entry(self.folder, "store.json", b"secret")
        self.assertEqual(private_files.list_entries(self.folder), ["store.json"])
        for name in ("STORE.JSON", "Store.Json"):
            with self.subTest(name=name), self.assertRaises(REFUSED):
                descriptor = private_files.open_read(self.folder, name)
                os.close(descriptor)
        with self.assertRaises(FileExistsError):
            private_files.create_entry(self.folder, "STORE.JSON", b"other")

    def test_the_short_name_is_not_opened(self):
        private_files.create_entry(self.folder, "a-long-file-name.json", b"secret")
        short = helpers.short_name(self.path / "a-long-file-name.json")
        if not short or Path(short).name == "a-long-file-name.json":
            self.skipTest("this volume keeps no short names")
        with self.assertRaises(REFUSED):
            descriptor = private_files.open_read(self.folder, Path(short).name)
            os.close(descriptor)


class AccessRules(WindowsTestCase):
    """Privacy is read from the file's own access rules, not from the folder it happens to lie in."""

    def test_a_file_another_account_may_read_is_not_private(self):
        private_files.write_private_file(self.path, "token", b"secret")
        self.assertTrue(private_files.is_private_and_mine(private_files.stat_entry(self.folder, "token")))
        helpers.allow_everyone_read(self.path / "token")
        self.assertFalse(private_files.is_private_and_mine(private_files.stat_entry(self.folder, "token")))
        with self.assertRaises(PrivateFileError):
            private_files.read_private_file(self.path / "token")

    def test_rules_inherited_from_the_parent_folder_are_refused_and_can_be_set_right(self):
        shared = self.path / "shared"
        private_files.make_folder(self.folder, "shared")
        helpers.allow_everyone_read_inside(shared)
        (shared / "token").write_bytes(b"secret")
        self.assertFalse(private_files.is_private_and_mine(private_files.stat_entry(self.folder, "shared")))
        inherited = helpers.access_rules(shared / "token")
        self.assertIn(helpers.EVERYONE_SID, {sid for sid, _mask, _type, _flags in inherited["entries"]})
        inside = private_files.open_child_folder(self.folder, "shared")
        self.addCleanup(inside.close)
        self.assertFalse(private_files.is_private_and_mine(private_files.stat_entry(inside, "token")))
        with self.assertRaises(PrivateFileError):
            private_files.read_private_file(shared / "token")
        private_files.set_private(shared / "token")
        rules = helpers.access_rules(shared / "token")
        self.assertTrue(rules["protected"])
        allowed = {sid for sid, _mask, _type, _flags in rules["entries"]}
        self.assertIn(helpers.user_sid(), allowed)
        self.assertNotIn(helpers.EVERYONE_SID, allowed)
        self.assertLessEqual(allowed, {helpers.user_sid(), helpers.SYSTEM_SID, helpers.ADMINISTRATORS_SID})
        # The folder above it still lets everyone in; the file's own list is what was set right.
        self.assertEqual(private_files.read_private_file(shared / "token", directory_check=False), b"secret")

    def test_a_folder_the_layer_makes_private_is_private_wherever_it_lies(self):
        outside = Path(tempfile.mkdtemp(prefix="qorqut-elsewhere-"))
        self.addCleanup(shutil.rmtree, outside, True)
        folder = private_files.make_private_directory(outside / "data")
        rules = helpers.access_rules(folder)
        self.assertEqual(rules["owner"], helpers.user_sid())
        self.assertTrue(rules["protected"])
        allowed = {sid for sid, _mask, _type, _flags in rules["entries"]}
        self.assertIn(helpers.user_sid(), allowed)
        self.assertLessEqual(allowed, {helpers.user_sid(), helpers.SYSTEM_SID, helpers.ADMINISTRATORS_SID})
        private_files.require_private_directory(folder)
        opened = private_files.open_folder(folder)
        self.addCleanup(opened.close)
        self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(opened)))
        path = private_files.write_private_file(folder, "token", b"secret")
        self.assertEqual(private_files.read_private_file(path), b"secret")

    def test_the_owner_of_a_file_is_reported_from_its_security_settings(self):
        private_files.write_private_file(self.path, "token", b"secret")
        info = private_files.stat_entry(self.folder, "token")
        self.assertTrue(private_files.is_mine(info))
        self.assertEqual(private_files.owner_of(info), helpers.user_sid())
        self.assertEqual(private_files.ownership_of(info)[0], helpers.user_sid())

    def test_a_file_others_may_read_is_still_writable_by_nobody_else(self):
        private_files.write_private_file(self.path, "token", b"secret")
        self.assertTrue(private_files.is_owner_only_writable(private_files.stat_entry(self.folder, "token")))
        helpers.allow_everyone_read(self.path / "token")
        info = private_files.stat_entry(self.folder, "token")
        self.assertFalse(private_files.is_private(info))
        self.assertTrue(private_files.is_owner_only_writable(info))

    def test_a_file_another_account_may_write_is_not_writable_by_nobody_else(self):
        private_files.write_private_file(self.path, "token", b"secret")
        helpers.set_access(self.path / "token", "D:P(A;;GR;;;" + helpers.EVERYONE_SID + ")(A;;FW;;;" + helpers.EVERYONE_SID + ")")
        info = private_files.stat_entry(self.folder, "token")
        self.assertFalse(private_files.is_owner_only_writable(info))
        # A plain stat carries no access list at all, so it proves nothing about who may write either.
        self.assertFalse(private_files.is_owner_only_writable((self.path / "token").stat()))


class Flushing(WindowsTestCase):
    """A folder has no flush of its own on Windows; a file is flushed through its own handle."""

    def test_a_folder_is_not_flushed_and_a_missing_one_is_refused(self):
        self.assertIsNone(private_files.fsync_directory(self.path))
        self.assertIsNone(private_files.sync_folder(self.folder))
        with self.assertRaises(OSError):
            private_files.fsync_directory(self.path / "missing")

    def test_a_flushed_file_is_read_by_another_program_at_once(self):
        private_files.create_entry(self.folder, "token", b"flushed", sync=True)
        reader = helpers.child("import sys; print(open(sys.argv[1], 'rb').read())", self.path / "token")
        out, err = reader.communicate(timeout=30)
        self.assertEqual(reader.returncode, 0, err)
        self.assertEqual(out.strip(), "b'flushed'")


class ReachingThroughAFolder(WindowsTestCase):
    """A name may be a relative path of more than one component, as the Unix half lets the system resolve it."""

    def test_a_name_that_reaches_through_folders_is_that_file(self):
        for name in ("Framework", "Framework/Versions"):
            private_files.open_child_folder(self.folder, name, create=True).close()
        private_files.create_entry(self.folder, "Framework/Versions/lib", b"code")
        self.assertEqual(self.read("Framework/Versions/lib"), b"code")
        self.assertEqual(private_files.list_entries(self.folder), ["Framework"])
        self.assertEqual(private_files.list_entries(self.path / "Framework" / "Versions"), ["lib"])

    def test_a_name_that_would_leave_the_folder_is_refused(self):
        for name in ("../escape", "one/../../escape", "/escape", "\\escape", "one/..\\escape", "one/./../../escape"):
            with self.subTest(name=name), self.assertRaises(REFUSED):
                private_files.create_entry(self.folder, name, b"x")
        self.assertEqual(private_files.list_entries(self.folder), [])

    def test_a_folder_on_the_way_is_not_created_here(self):
        with self.assertRaises(FileNotFoundError):
            private_files.create_entry(self.folder, "missing/lib", b"x")
        self.assertEqual(private_files.list_entries(self.folder), [])


if __name__ == "__main__":
    unittest.main()
