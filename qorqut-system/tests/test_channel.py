"""The local channel: listen, connect, who connected, and the control token."""
import errno
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from qorqut_system import channel, channel_unix, places, private_files
from qorqut_system.errors import PathChanged, UnsafePath, UnsupportedSystem


class Channel(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.path = self.root / "control.sock"

    def test_the_application_places_its_channel_under_the_bound_both_systems_share(self):
        """A path of 103 bytes fits, one of 104 does not: 104 is macOS's socket address, and Linux allows 108. A Windows
        pipe name is derived from its path, so no length of path is too long there."""
        self.assertTrue(channel.path_fits(self.path))
        if sys.platform == "win32":
            self.assertTrue(channel.path_fits("/" + "x" * 103))
            self.assertTrue(channel.path_fits(Path("/" + "y" * 103)))
            return
        self.assertTrue(channel.path_fits("/" + "x" * 102))
        self.assertFalse(channel.path_fits("/" + "x" * 103))
        self.assertTrue(channel.path_fits(Path("/" + "y" * 102)))      # a folder's own path is read as it is given
        self.assertFalse(channel.path_fits(Path("/" + "y" * 103)))

    def pair(self):
        listener = channel.listen(self.path, timeout=5)
        self.addCleanup(listener.close)
        connection = channel.connect(self.path, timeout=5)
        self.addCleanup(connection.close)
        accepted, _address = listener.accept()
        self.addCleanup(accepted.close)
        return listener, connection, accepted

    def test_a_caller_connects_the_socket_it_made_itself(self):
        listener = channel.listen(self.path, timeout=5)
        self.addCleanup(listener.close)
        connection = channel.new_socket()
        self.addCleanup(connection.close)
        channel.connect_socket(connection, self.path, timeout=5)
        accepted, _address = listener.accept()
        self.addCleanup(accepted.close)
        connection.sendall(b"made here\n")
        self.assertEqual(accepted.recv(64), b"made here\n")

    def test_a_client_and_a_listener_exchange_bytes(self):
        _listener, connection, accepted = self.pair()
        connection.sendall(b"hello\n")
        self.assertEqual(accepted.recv(64), b"hello\n")
        accepted.sendall(b"world\n")
        self.assertEqual(connection.recv(64), b"world\n")

    @unittest.skipIf(sys.platform == "win32", "a named pipe has an access rule instead of a mode")
    def test_the_channel_is_open_to_this_user_only(self):
        self.pair()
        info = self.path.lstat()
        self.assertTrue(stat.S_ISSOCK(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual(info.st_uid, os.geteuid())

    def test_the_other_end_is_this_process(self):
        _listener, _connection, accepted = self.pair()
        pid, uid = channel.peer(accepted)
        self.assertEqual(pid, os.getpid())
        if sys.platform != "win32":
            self.assertEqual(uid, os.geteuid())

    def test_each_end_of_a_connection_names_the_process_it_talks_to(self):
        """A Windows pipe names one named side of itself, never "the other one": an end that asked for its own side
        would report itself, and the managed client refuses a host whose pid is not the one it recorded."""
        child = ("import sys\n"
                 "from qorqut_system import channel\n"
                 "connection = channel.connect(sys.argv[1], timeout=20)\n"
                 "print(channel.peer(connection)[0], flush=True)\n")
        listener = channel.listen(self.path, timeout=20)
        self.addCleanup(listener.close)
        process = subprocess.Popen([sys.executable, "-c", child, str(self.path)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.wait, 20)
        accepted, _address = listener.accept()
        self.addCleanup(accepted.close)
        self.assertEqual(channel.peer(accepted)[0], process.pid, "the listener names the process that connected")
        self.assertEqual(int(process.stdout.readline().strip()), os.getpid(), "the caller names the listener's process")

    def test_the_caller_check_accepts_this_process(self):
        _listener, _connection, accepted = self.pair()
        self.assertTrue(channel.check_caller(accepted))
        self.assertTrue(channel.check_caller(accepted, pid=os.getpid()))

    def test_a_caller_can_bring_its_own_peer_reader(self):
        _listener, _connection, accepted = self.pair()
        uid = None if sys.platform == "win32" else os.geteuid()
        self.assertTrue(channel.check_caller(accepted, read_peer=lambda connection: (os.getpid(), uid)))
        self.assertFalse(channel.check_caller(accepted, read_peer=lambda connection: (os.getpid(), None)
                                              if sys.platform != "win32" else (None, None)))
        if sys.platform != "win32":
            self.assertFalse(channel.check_caller(accepted, read_peer=lambda connection: (os.getpid(), os.geteuid() + 1)))

    @unittest.skipIf(sys.platform == "win32", "Windows reports no user id; the pipe's access rule is the user check")
    def test_the_caller_check_refuses_another_process_or_user(self):
        _listener, _connection, accepted = self.pair()
        self.assertFalse(channel.check_caller(accepted, uid=os.geteuid() + 1))
        self.assertFalse(channel.check_caller(accepted, pid=os.getpid() + 1))

    def test_a_channel_that_nothing_watches_is_refused(self):
        with self.assertRaises(OSError):
            channel.connect(self.root / "missing.sock", timeout=2)

    @unittest.skipIf(sys.platform == "win32", "Windows creates no file for its channel")
    def test_a_socket_a_listener_that_is_gone_left_behind_is_replaced(self):
        first = channel.listen(self.path)
        first.close()
        self.assertTrue(self.path.exists())
        second = channel.listen(self.path)
        second.close()

    @unittest.skipIf(sys.platform == "win32", "a Windows channel is a named pipe, not a file that can be left behind")
    def test_a_socket_somebody_still_listens_on_is_never_taken_over(self):
        first = channel.listen(self.path)
        self.addCleanup(first.close)
        with self.assertRaises(OSError) as raised:
            channel.listen(self.path)
        self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
        self.assertTrue(self.path.is_socket())
        client = channel.connect(self.path, timeout=2)                 # the first listener still has its path
        client.close()

    @unittest.skipIf(places.channel_path_limit() is None, "this system has no channel path limit")
    def test_a_path_too_long_is_refused(self):
        with self.assertRaises(UnsafePath):
            channel.listen(self.root / ("x" * (places.channel_path_limit() + 1)))


class Token(unittest.TestCase):
    def test_a_token_is_long_and_fresh(self):
        first, second = channel.new_token(), channel.new_token()
        self.assertIsInstance(first, str)
        self.assertGreaterEqual(len(first), 32)
        self.assertNotEqual(first, second)

    def test_a_token_matches_only_itself(self):
        token = channel.new_token()
        self.assertTrue(channel.token_matches(token, token))
        self.assertFalse(channel.token_matches(token, token + "x"))
        self.assertFalse(channel.token_matches(token, None))
        self.assertFalse(channel.token_matches(None, token))


class DirectoryChannel(unittest.TestCase):
    """A channel whose name lies inside an open private directory: the form the recovery administration uses on Linux."""

    def setUp(self):
        if sys.platform == "win32":
            self.skipTest("a named pipe has no name inside a folder")
        if not sys.platform.startswith("linux"):
            self.skipTest("only Linux has the descriptor paths this needs; DirectoryChannelElsewhere checks the refusal")
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.handle = os.open(self.root, os.O_RDONLY)
        self.addCleanup(os.close, self.handle)

    def meet(self):
        listener, identity = channel.listen_in_directory(self.handle, "control.sock", timeout=5)
        self.addCleanup(listener.close)
        connection = channel.connect_in_directory(self.handle, "control.sock", timeout=5)
        self.addCleanup(connection.close)
        accepted, _address = listener.accept()
        self.addCleanup(accepted.close)
        return listener, identity, connection, accepted

    def test_a_listener_and_a_client_meet_inside_the_directory(self):
        _listener, _identity, connection, accepted = self.meet()
        connection.sendall(b"hello\n")
        self.assertEqual(accepted.recv(64), b"hello\n")
        self.assertEqual(stat.S_IMODE((self.root / "control.sock").stat().st_mode), 0o600)

    def test_an_entry_that_is_already_there_is_never_replaced(self):
        (self.root / "taken").write_bytes(b"x")
        with self.assertRaises(FileExistsError):
            channel.listen_in_directory(self.handle, "taken")
        self.assertEqual((self.root / "taken").read_bytes(), b"x")

    def test_only_the_socket_that_was_created_is_removed(self):
        listener, identity = channel.listen_in_directory(self.handle, "control.sock")
        listener.close()
        self.assertTrue((self.root / "control.sock").exists())
        channel.remove_in_directory(self.handle, "control.sock", (identity[0], identity[1] + 1))
        self.assertTrue((self.root / "control.sock").exists(), "a path with another identity was removed")
        channel.remove_in_directory(self.handle, "control.sock", identity)
        self.assertFalse((self.root / "control.sock").exists())

    def test_a_path_that_is_not_the_expected_socket_is_refused(self):
        (self.root / "plain").write_bytes(b"x")
        with self.assertRaises(UnsafePath):
            channel.connect_in_directory(self.handle, "plain")
        with self.assertRaises(UnsafePath):
            channel.connect_in_directory(self.handle, "missing.sock")

    def test_a_path_that_changed_while_it_was_secured_is_told_apart(self):
        real, calls = channel_unix._entry, []

        def renamed(dir_fd, name):
            identity, info = real(dir_fd, name)
            calls.append(identity)
            if len(calls) == 2:                      # the check after the mode was set sees another object
                return (identity[0], identity[1] + 1), info
            return identity, info

        with mock.patch.object(channel_unix, "_entry", renamed):
            with self.assertRaises(PathChanged):
                channel.listen_in_directory(self.handle, "changing.sock")
        self.assertFalse((self.root / "changing.sock").exists())

    def test_a_socket_that_could_not_be_secured_is_a_plain_failure(self):
        real, calls = channel_unix._entry, []

        def not_a_socket(dir_fd, name):
            identity, info = real(dir_fd, name)
            calls.append(identity)
            if len(calls) == 2:
                return identity, types.SimpleNamespace(st_mode=0o100600)
            return identity, info

        with mock.patch.object(channel_unix, "_entry", not_a_socket):
            with self.assertRaises(UnsafePath) as raised:
                channel.listen_in_directory(self.handle, "wrong-kind.sock")
        self.assertNotIsInstance(raised.exception, PathChanged)
        self.assertFalse((self.root / "wrong-kind.sock").exists())


class DirectoryChannelThroughTheFolder(unittest.TestCase):
    """The same three calls take the layer folder itself, which is the form the recovery administration passes."""

    def setUp(self):
        if sys.platform == "win32":
            self.skipTest("a named pipe has no name inside a folder")
        if not sys.platform.startswith("linux"):
            self.skipTest("only Linux has the descriptor paths this needs")
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.folder = private_files.open_folder(self.root)
        self.addCleanup(self.folder.close)

    def test_a_listener_and_a_client_meet_inside_the_open_folder(self):
        listener, identity = channel.listen_in_directory(self.folder, "control.sock", timeout=5)
        self.addCleanup(listener.close)
        connection = channel.connect_in_directory(self.folder, "control.sock", timeout=5)
        self.addCleanup(connection.close)
        accepted, _address = listener.accept()
        self.addCleanup(accepted.close)
        connection.sendall(b"hello\n")
        self.assertEqual(accepted.recv(64), b"hello\n")
        self.assertEqual(stat.S_IMODE((self.root / "control.sock").stat().st_mode), 0o600)
        listener.close()
        channel.remove_in_directory(self.folder, "control.sock", identity)
        self.assertFalse((self.root / "control.sock").exists())


@unittest.skipIf(sys.platform.startswith("linux") or sys.platform == "win32",
                 "Linux listens inside a folder, and Windows has no name inside a folder for its channel")
class DirectoryChannelElsewhere(unittest.TestCase):
    """Another Unix system, a Mac for one, refuses a channel inside a folder before anything is made, as before."""

    def test_listening_and_connecting_inside_a_folder_are_refused(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        handle = os.open(root, os.O_RDONLY)
        self.addCleanup(os.close, handle)
        with self.assertRaises(UnsupportedSystem):
            channel.listen_in_directory(handle, "control.sock")
        with self.assertRaises(UnsupportedSystem):
            channel.connect_in_directory(handle, "control.sock")
        self.assertEqual(list(root.iterdir()), [])


class Loading(unittest.TestCase):
    def test_the_module_names_its_operations(self):
        self.assertEqual(sorted(channel.__all__),
                         ["check_caller", "connect", "connect_in_directory", "connect_socket", "listen", "listen_here",
                          "listen_in_directory", "new_socket", "new_token", "path_fits", "peer", "remove_in_directory",
                          "token_matches"])


if __name__ == "__main__":
    unittest.main()