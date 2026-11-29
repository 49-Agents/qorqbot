"""The local channel on Windows: a named pipe that only its creator may make, and the one caller it admits.

These tests run on Windows only. They state what the layer must do there: the listener owns the name before anybody
else can take it, a second listener is refused, the caller's account is read from the pipe and compared with ours, and
the connection object offers the methods the callers use.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import tempfile
import unittest

from qorqut_system import channel
from qorqut_system.errors import UnsupportedSystem

import windows_helpers as helpers

CONNECTS_ITSELF = """
import sys
from qorqut_system import channel
connection = channel.new_socket()
channel.connect_socket(connection, sys.argv[1], timeout=20)
connection.settimeout(20)
connection.sendall(b"hello from the client\\n")
print(connection.recv(64).decode().strip(), flush=True)
connection.close()
"""

CLIENT = """
import sys
from qorqut_system import channel
connection = channel.connect(sys.argv[1], timeout=20)
connection.settimeout(20)
connection.sendall(b"hello from the client\\n")
print("connected", flush=True)
print(connection.recv(64).decode().strip(), flush=True)
connection.close()
"""


@unittest.skipUnless(helpers.WINDOWS, "a named pipe is the Windows form of the local channel")
class Pipes(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="qorqut-channel-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.path = self.folder / "control.sock"

    def meet(self):
        listener = channel.listen(self.path, timeout=20)
        self.addCleanup(listener.close)
        client = helpers.child(CLIENT, self.path)
        self.addCleanup(helpers.close_child, client)
        helpers.wait_for_line(client, "connected")
        accepted, _address = listener.accept()
        self.addCleanup(accepted.close)
        return client, accepted

    def test_a_client_and_a_listener_exchange_bytes(self):
        client, accepted = self.meet()
        self.assertEqual(accepted.recv(64), b"hello from the client\n")
        accepted.sendall(b"hello from the server\n")
        self.assertEqual(client.stdout.readline().strip(), "hello from the server")

    def test_the_other_end_is_that_process_and_this_user(self):
        client, accepted = self.meet()
        pid, account = channel.peer(accepted)
        self.assertEqual(pid, client.pid)
        self.assertEqual(account, helpers.user_sid())

    def test_the_caller_check_accepts_that_process_and_account(self):
        client, accepted = self.meet()
        self.assertTrue(channel.check_caller(accepted))
        self.assertTrue(channel.check_caller(accepted, pid=client.pid))
        self.assertFalse(channel.check_caller(accepted, pid=os.getpid()))
        self.assertTrue(channel.check_caller(accepted, uid=helpers.user_sid()))
        self.assertFalse(channel.check_caller(accepted, uid=helpers.EVERYONE_SID))

    def test_the_listener_owns_the_name_before_anyone_else_can_take_it(self):
        first = channel.listen(self.path)
        try:
            with self.assertRaises(OSError):
                channel.listen(self.path)
        finally:
            first.close()
        second = channel.listen(self.path)
        second.close()

    def test_a_channel_that_nothing_watches_is_refused(self):
        with self.assertRaises(OSError):
            channel.connect(self.path, timeout=2)

    def test_the_channel_leaves_no_file_behind(self):
        listener = channel.listen(self.path)
        listener.close()
        self.assertFalse(self.path.exists())

    def test_the_forms_that_need_a_name_inside_a_folder_are_refused(self):
        for call in (lambda: channel.listen_in_directory(None, "control"),
                     lambda: channel.connect_in_directory(None, "control"),
                     lambda: channel.remove_in_directory(None, "control", None)):
            with self.subTest(call=call), self.assertRaises(UnsupportedSystem):
                call()

    def test_a_connection_the_caller_connects_itself_is_the_form_the_client_uses(self):
        listener = channel.listen(self.path, timeout=20)
        self.addCleanup(listener.close)
        connection = channel.new_socket()
        self.addCleanup(connection.close)
        client = helpers.child(CONNECTS_ITSELF, self.path)
        self.addCleanup(helpers.close_child, client)
        accepted, _address = listener.accept()
        self.addCleanup(accepted.close)
        connection_seen = accepted.recv(64)
        self.assertEqual(connection_seen, b"hello from the client\n")
        accepted.sendall(b"hello from the server\n")
        self.assertEqual(client.stdout.readline().strip(), "hello from the server")

    def test_an_accept_that_times_out_can_be_asked_again(self):
        listener = channel.listen(self.path, timeout=0.2)
        self.addCleanup(listener.close)
        with self.assertRaises(socket.timeout):
            listener.accept()
        client = helpers.child(CONNECTS_ITSELF, self.path)
        self.addCleanup(helpers.close_child, client)
        accepted, _address = listener.accept()
        self.addCleanup(accepted.close)
        self.assertEqual(accepted.recv(64), b"hello from the client\n")


if __name__ == "__main__":
    unittest.main()