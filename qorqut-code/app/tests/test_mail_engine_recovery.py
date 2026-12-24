"""A mail service that is interrupted twice: each next service recovers the engine the last one left, with one engine at a time on
the mail store, the accounts handed over again and no secret in any file but the endpoint. ``test_mail_engine_supervisor`` has
each uncertain case by itself."""
import os
import signal
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from mail_engine_fixture import Scene, until  # noqa: E402

from qorqut.mail_engine import owner  # noqa: E402
from qorqut.mail_engine.client import ENDPOINT_FILE, Engine  # noqa: E402

ACCOUNT = {"address": "me@example.com", "client_id": "cid", "client_secret": "secret-of-the-client", "refresh_token": "key-to-refresh"}


class TwoInterruptions(unittest.TestCase):
    def setUp(self):
        self.scene = Scene(self)

    def interrupted_twice(self, *, launcher):
        scene, seen, tokens = self.scene, [], []
        other = scene.unrelated()
        for number in (1, 2, 3):
            service = scene.service(launcher=launcher, accounts=[ACCOUNT])
            data, record = scene.endpoint(), scene.record()
            self.assertEqual(record["pid"] != data["pid"], launcher)
            self.assertTrue(until(lambda: [item["address"] for item in Engine(scene.paths).accounts()] == ["me@example.com"]),
                            "the account was not handed over")
            self.assertEqual(scene.starts(), number)                      # one start for each service, and no more
            for url, birth in seen:                                       # the engines before it have ended
                self.assertFalse(scene.answers(url))
                self.assertNotEqual(birth, record["birth"])
            self.assertFalse(scene.lock_free())
            seen.append((data["url"], record["birth"]))
            tokens.append(data["token"])
            if number < 3:
                service.kill()
                self.assertEqual(service.wait(), -signal.SIGKILL if os.name == "posix" else 1)
                self.assertTrue(scene.answers(data["url"]), "the engine did not outlive its service")
        self.assertEqual(len({*tokens}), 3)
        self.assertIsNone(other.poll())
        self.assertFalse((scene.directory / owner.STOP_FILE).exists())
        self.secrets_stay([*tokens, *(ACCOUNT[name] for name in ("address", "client_secret", "refresh_token"))])

    def secrets_stay(self, secrets):
        """No token and nothing of the account is in a log or in a private file other than the endpoint. Names only on a failure."""
        logs = [self.scene.root / "service.log", self.scene.paths.instance_root / "logs" / "mail-engine" / "engine.log"]
        self.assertEqual([path.name for path in logs if not path.exists()], [])
        private = [path for path in self.scene.directory.iterdir() if path.name != ENDPOINT_FILE]
        self.assertTrue({owner.OWNER_FILE, owner.LAUNCH_FILE} <= {path.name for path in private})
        found = [path.name for path in (*logs, *private) if any(secret.encode() in path.read_bytes() for secret in secrets)]
        self.assertEqual(found, [])

    def test_with_the_engine_as_the_direct_child(self):
        self.interrupted_twice(launcher=False)

    def test_with_the_engine_behind_a_launcher(self):
        self.interrupted_twice(launcher=True)


if __name__ == "__main__":
    unittest.main()
