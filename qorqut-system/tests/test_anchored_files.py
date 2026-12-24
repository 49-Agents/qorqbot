"""Anchored file reads must either do the whole walk or refuse before opening anything."""
import errno
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_system import anchored_files
from qorqut_system.errors import UnexpectedFileType, UnsupportedSystem


class LocalOS:
    """Override selected calls in the opener without patching os for other users."""

    def __getattr__(self, name):
        return getattr(os, name)


class Capabilities(unittest.TestCase):
    def test_each_required_primitive_is_checked_before_opening(self):
        # Keep the advertised functions consistent with the test doubles. Otherwise merely patching
        # os.open would remove it from supports_dir_fd and mask every other missing capability.
        system = SimpleNamespace(name="posix", O_RDONLY=os.O_RDONLY, stat=os.stat, fstat=os.fstat,
                                 fdopen=os.fdopen, close=os.close)
        system.open = mock.Mock(side_effect=AssertionError("walk started"))
        system.supports_dir_fd = {system.open, system.stat}
        system.supports_follow_symlinks = {system.stat}
        flags = ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK", "O_NOCTTY")
        for i, flag in enumerate(flags):
            setattr(system, flag, 1 << i)
        with mock.patch.object(anchored_files, "os", system):
            anchored_files.require_supported()
            for name in (*flags, "O_RDONLY", "open", "stat", "fstat", "fdopen", "close"):
                with self.subTest(name), mock.patch.object(system, name):
                    delattr(system, name)
                    with self.assertRaises(UnsupportedSystem):
                        anchored_files.open_regular(("dir", "file"))
            for attribute, remaining in (("supports_dir_fd", {system.open}), ("supports_dir_fd", {system.stat}),
                                         ("supports_follow_symlinks", set())):
                with self.subTest(attribute, remaining=remaining), mock.patch.object(system, attribute, remaining):
                    with self.assertRaises(UnsupportedSystem):
                        anchored_files.open_regular(("dir", "file"))
        system.open.assert_not_called()


@unittest.skipUnless(os.name == "posix", "Uses Unix directory descriptors and symbolic links")
class UnixWalk(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.root / "folder"
        self.folder.mkdir()
        self.path = self.folder / "file"
        self.path.write_bytes(b"original")
        self.parts = self.path.parts[1:]
        self.system = LocalOS()
        self.enterContext(mock.patch.object(anchored_files, "os", self.system))

    def test_an_advertised_operation_can_be_unavailable_at_runtime(self):
        for error in (NotImplementedError(), OSError(errno.ENOTSUP, "unavailable")):
            with self.subTest(error):
                self.system.stat = mock.Mock(side_effect=error)
                self.system.supports_dir_fd = {os.open, self.system.stat}
                self.system.supports_follow_symlinks = {self.system.stat}
                with self.assertRaises(UnsupportedSystem):
                    anchored_files.open_regular(self.parts)

    def test_special_file_is_not_opened_and_all_parent_descriptors_close(self):
        self.path.unlink()
        os.mkfifo(self.path)
        opened = []

        def record(name, flags, *, dir_fd=None):
            self.assertNotEqual(name, "file")
            self.assertEqual(dir_fd, opened[-1] if opened else None)
            expected = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
            if opened:
                expected |= os.O_NOFOLLOW
            self.assertEqual(flags, expected)
            fd = os.open(name, flags, dir_fd=dir_fd)
            opened.append(fd)
            return fd

        self.system.open = record
        self.system.supports_dir_fd = {record, os.stat}
        with self.assertRaises(UnexpectedFileType) as raised:
            anchored_files.open_regular(self.parts)
        self.assertTrue(stat.S_ISFIFO(raised.exception.mode))
        self.assertEqual(len(opened), len(self.parts))
        for fd in opened:
            with self.assertRaises(OSError) as closed:
                os.fstat(fd)
            self.assertEqual(closed.exception.errno, errno.EBADF)

    def test_a_link_in_any_position_is_refused(self):
        for target, tail in ((self.root, ("folder", "file")), (self.folder, ("file",)), (self.path, ())):
            with self.subTest(target):
                link = self.root / "link"
                link.symlink_to(target)
                with self.assertRaises(UnexpectedFileType) as raised:
                    anchored_files.open_regular((*link.parts[1:], *tail))
                self.assertTrue(stat.S_ISLNK(raised.exception.mode))
                link.unlink()

    def test_the_open_uses_the_parent_it_holds_even_if_the_directory_name_moves(self):
        def swap(name, *, dir_fd, follow_symlinks):
            self.assertEqual(name, "file")
            self.assertFalse(follow_symlinks)
            result = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            self.folder.rename(self.root / "moved")
            self.folder.mkdir()
            self.path.write_bytes(b"replacement")
            return result

        self.system.open = mock.Mock(wraps=os.open)
        self.system.stat = swap
        self.system.supports_dir_fd = {self.system.open, swap}
        self.system.supports_follow_symlinks = {swap}
        stream, info = anchored_files.open_regular(self.parts)
        with stream:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
            self.system.open.assert_called_with("file", flags, dir_fd=mock.ANY)
            self.assertFalse(os.get_inheritable(stream.fileno()))
            self.assertEqual(info, os.fstat(stream.fileno()))
            self.assertEqual(stream.read(), b"original")

    def test_recheck_refuses_a_nonregular_descriptor_and_closes_it(self):
        descriptor = None

        def changed(fd):
            nonlocal descriptor
            descriptor = fd
            return SimpleNamespace(st_mode=stat.S_IFIFO)

        self.system.fstat = changed
        with self.assertRaises(UnexpectedFileType) as raised:
            anchored_files.open_regular(self.parts)
        self.assertTrue(stat.S_ISFIFO(raised.exception.mode))
        with self.assertRaises(OSError) as closed:
            os.fstat(descriptor)
        self.assertEqual(closed.exception.errno, errno.EBADF)

    def test_only_single_names_are_allowed_in_the_walk(self):
        for name in ("", ".", "..", "a/b", "/file", "a\0b"):
            with self.subTest(name), self.assertRaises(ValueError):
                anchored_files.open_regular((*self.parts[:-1], name))
