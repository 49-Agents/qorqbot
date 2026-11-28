"""The peer of a Unix socket: real sockets on this platform, and each platform's parsing with its own socket options."""
import os
import socket
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from qorqut import unix_peer
from qorqut.managed_runtime import state as layout


class Options:
    """A connection whose getsockopt answers from a table keyed by (level, option)."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def getsockopt(self, level, option, size):
        self.asked.append((level, option, size))
        answer = self.answers[(level, option)]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def xucred(uid, version=unix_peer.XUCRED_VERSION):
    return struct.pack("=IIh2x16I", version, uid, 1, *([20] + [0] * 15))


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "Unix sockets")
class RealSocketTests(unittest.TestCase):
    def test_a_socketpair_names_this_process_and_user(self):
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with left, right:
            self.assertEqual(unix_peer.peer_credentials(left), (os.getpid(), os.getuid()))
            self.assertEqual(unix_peer.peer_uid(right), os.getuid())
            self.assertEqual(layout.peer_credentials(left), (os.getpid(), os.getuid()))

    def test_a_connection_from_a_child_process_names_the_child(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            path = str(Path(directory) / "peer.sock")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(path)
                server.listen(1)
                server.settimeout(20)
                child = subprocess.Popen([sys.executable, "-I", "-c",
                    "import socket,sys\nc=socket.socket(socket.AF_UNIX)\nc.connect(sys.argv[1])\nc.recv(1)", path])
                try:
                    connection, _ = server.accept()
                    with connection:
                        self.assertEqual(unix_peer.peer_credentials(connection), (child.pid, os.getuid()))
                        connection.sendall(b".")
                finally:
                    child.wait(20)


class DarwinTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(unix_peer.sys, "platform", "darwin")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pid_and_uid_come_from_local_peerpid_and_local_peercred(self):
        connection = Options({(0, 0x002): struct.pack("=i", 4321), (0, 0x001): xucred(501)})
        self.assertEqual(unix_peer.peer_credentials(connection), (4321, 501))
        self.assertEqual(connection.asked, [(0, 0x002, 4), (0, 0x001, 76)])

    def test_an_unknown_xucred_version_gives_no_uid(self):
        connection = Options({(0, 0x002): struct.pack("=i", 4321), (0, 0x001): xucred(501, version=7)})
        self.assertEqual(unix_peer.peer_credentials(connection), (4321, None))

    def test_a_refused_option_gives_none(self):
        connection = Options({(0, 0x002): OSError(22, "Invalid argument"), (0, 0x001): xucred(501)})
        self.assertEqual(unix_peer.peer_credentials(connection), (None, None))

    def test_a_short_answer_gives_none(self):
        connection = Options({(0, 0x002): struct.pack("=i", 4321), (0, 0x001): b"\0\0"})
        self.assertEqual(unix_peer.peer_credentials(connection), (4321, None))


class LinuxTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(unix_peer.sys, "platform", "linux")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pid_and_uid_come_from_so_peercred(self):
        fake = types.SimpleNamespace(SOL_SOCKET=1, SO_PEERCRED=17)
        connection = Options({(1, 17): struct.pack("3i", 99, 1000, 1000)})
        with mock.patch.object(unix_peer, "socket", fake):
            self.assertEqual(unix_peer.peer_credentials(connection), (99, 1000))
        self.assertEqual(connection.asked, [(1, 17, 12)])

    def test_a_platform_without_so_peercred_gives_none_instead_of_raising(self):
        with mock.patch.object(unix_peer, "socket", types.SimpleNamespace(SOL_SOCKET=1)):
            self.assertEqual(unix_peer.peer_credentials(Options({})), (None, None))
            self.assertIsNone(unix_peer.peer_uid(Options({})))


if __name__ == "__main__":
    unittest.main()
