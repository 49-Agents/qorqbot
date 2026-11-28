"""The local program gateway identifies its caller by the socket peer's uid on Linux and on macOS."""
import contextlib
import hashlib
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from qorqut_telegram.config import GatewayConfig, ProducerBinding
from qorqut_telegram.gateway import Gateway

SECRET = "s" * 32


class Events:
    def get(self, _key):
        return None


class Bridge:
    def __init__(self, socket_path, peer_uid=None):
        producer = ProducerBinding("monitor", hashlib.sha256(SECRET.encode()).hexdigest(), peer_uid)
        self.config = NS(enabled=True, gateway=GatewayConfig(True, socket_path, (producer,)))

    @contextlib.contextmanager
    def read(self):
        yield NS(repository=lambda _name: Events())


def ask(path, request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(path))
        client.sendall((json.dumps(request) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = client.recv(4096)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "Unix sockets")
class GatewayPeerTests(unittest.TestCase):
    def serve(self, peer_uid=None):
        directory = Path(tempfile.mkdtemp(dir="/tmp"))
        self.addCleanup(lambda: os.rmdir(directory) if directory.exists() else None)
        os.chmod(directory, 0o700)
        bridge = Bridge(directory / "g" / "gateway.sock", peer_uid)
        gateway = Gateway(bridge)
        gateway.start(bridge.config)
        self.addCleanup(lambda: (gateway.stop(), os.rmdir(directory / "g")))
        return gateway.path

    def test_this_users_program_is_accepted(self):
        path = self.serve()
        answer = ask(path, {"action": "status", "secret": SECRET, "event_key": "disk"})
        self.assertEqual(answer["error"]["code"], "not_found")          # authenticated: the lookup ran

    def test_a_wrong_secret_is_refused(self):
        path = self.serve()
        answer = ask(path, {"action": "status", "secret": "x" * 32, "event_key": "disk"})
        self.assertEqual(answer["error"]["code"], "unauthenticated")

    def test_another_expected_uid_is_refused(self):
        path = self.serve(peer_uid=os.geteuid() + 1)
        answer = ask(path, {"action": "status", "secret": SECRET, "event_key": "disk"})
        self.assertEqual(answer["error"]["code"], "unauthenticated")

    def test_a_platform_that_cannot_name_the_peer_is_refused(self):
        path = self.serve()
        with mock.patch("qorqut_telegram.gateway.unix_peer.peer_uid", return_value=None):
            answer = ask(path, {"action": "status", "secret": SECRET, "event_key": "disk"})
        self.assertEqual(answer["error"]["code"], "unauthenticated")


if __name__ == "__main__":
    unittest.main()
