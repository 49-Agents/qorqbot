"""Slack, WhatsApp and Telegram say that they did not stop while one of their threads is still alive.

The host counts a stop that returns as the proof that nothing of the service runs. A backup copies the store on that proof."""
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace as NS
import unittest

for _name in ("slack", "telegram", "whatsapp"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / _name / "code"))

from qorqut_slack.listener import Listener  # noqa: E402
from qorqut_slack.setup import SlackSetup  # noqa: E402
from qorqut_telegram.bridge import TelegramBridge  # noqa: E402
from qorqut_telegram.gateway import Gateway  # noqa: E402
from qorqut_whatsapp.setup import Setup  # noqa: E402


class HeldThreads(unittest.TestCase):
    def setUp(self):
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = NS(instance_root=Path(folder.name))

    def held(self):
        thread = threading.Thread(target=self.release.wait, args=(60,), daemon=True)
        thread.start()
        return thread

    def check(self, service, thread):
        with self.assertRaises(TimeoutError):
            service.stop(timeout=0.1)
        with self.assertRaises(TimeoutError):                       # asked again, it still does not say that it stopped
            service.stop(timeout=0.1)
        self.release.set()
        thread.join(10)
        service.stop(timeout=5)

    def slack(self):
        listener = Listener(self.paths, lambda event: None)
        listener._thread = self.held()
        return listener

    def test_slack(self):
        listener = self.slack()
        self.check(listener, listener._thread)
        self.assertFalse(listener.running())

    def test_a_slack_set_up_step_goes_on_while_the_listener_ends(self):
        listener = self.slack()
        real = listener.stop
        listener.stop = lambda timeout=0.1: real(timeout)
        with self.assertLogs("qorqut_slack.setup", "WARNING"):
            SlackSetup._stop_listener(NS(listener=listener))

    def test_the_telegram_server_and_its_requests(self):
        for name in ("server", "request"):
            with self.subTest(name):
                self.release = threading.Event()
                self.addCleanup(self.release.set)
                gateway, thread = Gateway(None), self.held()
                if name == "server":
                    gateway._thread = thread
                else:
                    gateway._workers.add(thread)
                self.check(gateway, thread)
                self.assertFalse(gateway.running)

    def test_a_telegram_failure_is_reported_although_the_gateway_still_ends(self):
        gateway = Gateway(None)
        gateway._thread = self.held()
        real, degraded = gateway.stop, []
        gateway.stop = lambda: real(0.1)
        bridge = NS(gateway=gateway, _ready=threading.Event(), _component=lambda code: "store",
                    degrade=lambda *values: degraded.append(values))
        with self.assertLogs("qorqut_telegram.bridge", "WARNING"):
            TelegramBridge.fail_closed(bridge, NS(code="synthetic"), stop_gateway=True)
        self.assertEqual(degraded, [("store", "synthetic")])

    def test_the_whatsapp_set_up(self):
        receiver = NS(stopped=0)

        def stop(timeout):
            receiver.stopped += 1
        receiver.stop = stop
        setup = Setup(self.paths, receiver, NS())
        setup.finisher = self.held()
        with self.assertRaises(TimeoutError):
            setup.stop(timeout=0.1)
        self.assertEqual((receiver.stopped, setup.stopping.is_set()), (1, True))     # the receiver is ended all the same
        self.check(setup, setup.finisher)
        self.assertFalse(setup.stopping.is_set())                   # so the set-up can start again


if __name__ == "__main__":
    unittest.main()
