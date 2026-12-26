"""The Socket Mode listener against a fake socket: dormancy, acknowledgement, de-duplication, reconnects, stopping."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.contracts import DomainError

# The extension is bundled source beside the host (qorqut-code/extensions/slack/code); it is not installed in the test environment.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "slack" / "code"))

from qorqut_slack import listener, store  # noqa: E402

RECORD = {"team_id": "T1", "team_name": "Acme", "user_id": "U1", "user_name": "owner", "agent_id": "agent-1",
          "app_token": "xapp-1-SECRETAPP", "user_token": "xoxp-SECRETUSER", "connected_at": "2026-11-29T10:00:00+00:00"}


def hello():
    return json.dumps({"type": "hello", "num_connections": 1})


def disconnect():
    return json.dumps({"type": "disconnect", "reason": "refresh_requested"})


def message(event_id="Ev1", envelope="e1", text="hi", **extra):
    event = {"type": "message", "channel": "D1", "channel_type": "im", "user": "U2", "text": text, "ts": "1.5", **extra}
    return json.dumps({"envelope_id": envelope, "type": "events_api", "accepts_response_payload": False,
                       "payload": {"team_id": "T1", "event_id": event_id, "event": event}})


class FakeSocket:
    """Plays a script; an item that is an exception is raised, a string is returned. When the script ends the socket
    drops (ConnectionError) unless ``then`` says to stay quiet until closed."""

    def __init__(self, script, *, then="drop", log=None):
        self.script, self.then, self.log = list(script), then, log if log is not None else []
        self.sent, self.closed = [], threading.Event()

    def recv(self, timeout=None):
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if self.then == "drop":
            raise ConnectionError("closed")
        if self.closed.wait(timeout or 0.05):
            raise ConnectionError("closed")
        raise TimeoutError()

    def send(self, text):
        self.sent.append(json.loads(text))
        self.log.append(("ack", json.loads(text)["envelope_id"]))

    def close(self):
        self.closed.set()


class Rig:
    """Wires a Listener to a temp instance, a queue of fake sockets and recorded sleeps; ``run()`` plays it on this thread."""

    def __init__(self, test, sockets=(), *, record=RECORD, urls=None, max_sleeps=10):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        if record:
            store.save(self.root, record)
        self.sockets, self.sleeps, self.events, self.log = list(sockets), [], [], []
        self.opened, self.connected_to = [], []
        self.urls, self.max_sleeps, self.fail_open = iter(urls or []), max_sleeps, None
        self.listener = listener.Listener(NS(instance_root=self.root), self.on_message, open_url=self.open_url,
                                          connect=self.connect, sleep=self.sleep)

    def on_message(self, event):
        self.log.append(("message", event["event_id"]))
        self.events.append(event)

    def open_url(self, app_token):
        self.opened.append(app_token)
        if self.fail_open is not None:
            problem = self.fail_open
            if isinstance(problem, list):
                problem = problem.pop(0) if problem else None
            if problem:
                raise problem
        return "wss://example/%d" % len(self.opened)

    def connect(self, url):
        self.connected_to.append(url)
        if not self.sockets:
            self.listener._stop.set()   # the script is over: end the loop instead of reconnecting forever
            raise OSError("no more sockets")
        socket = self.sockets.pop(0)
        socket.log = self.log
        return socket

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if len(self.sleeps) >= self.max_sleeps:
            self.listener._stop.set()

    def run(self):
        self.listener._run()
        return self


class Dormant(unittest.TestCase):
    def test_no_record_means_no_thread_and_no_contact(self):
        rig = Rig(self, record=None)
        rig.listener.start()
        self.assertFalse(rig.listener.running())
        self.assertEqual((rig.opened, rig.connected_to), ([], []))
        self.assertEqual(rig.listener.state(), {"connected": False, "last_error": None, "since": None})
        rig.listener.stop()

    def test_refused_store_is_a_fixed_word_and_contacts_nobody(self):
        rig = Rig(self)
        os.chmod(rig.root / "private" / "extensions" / "slack" / "connection.json", 0o644)
        rig.listener.start()
        self.assertFalse(rig.listener.running())
        self.assertEqual(rig.listener.state()["last_error"], "store_refused")
        self.assertEqual(rig.opened, [])

    def test_record_removed_while_running_ends_the_loop(self):
        rig = Rig(self, [FakeSocket([hello(), disconnect()])])
        rig.listener.on_message = lambda event: None
        original = rig.connect

        def connect_then_disconnect_record(url):
            socket = original(url)
            store.delete(rig.root)
            return socket
        rig.listener._connect = connect_then_disconnect_record
        rig.run()
        self.assertEqual(len(rig.connected_to), 1)
        self.assertFalse(rig.listener.state()["connected"])


class Receiving(unittest.TestCase):
    def test_every_envelope_with_an_id_is_acknowledged_before_on_message(self):
        socket = FakeSocket([hello(), json.dumps({"envelope_id": "h", "type": "hello"}), message("Ev1", "e1"),
                             json.dumps({"envelope_id": "s1", "type": "slash_commands", "payload": {}}),
                             json.dumps({"envelope_id": "i1", "type": "interactive", "payload": {}}),
                             message("Ev2", "e2", subtype="message_changed")])
        rig = Rig(self, [socket], max_sleeps=1).run()
        self.assertEqual([item["envelope_id"] for item in socket.sent], ["h", "e1", "s1", "i1", "e2"])
        self.assertEqual(rig.log[:2], [("ack", "h"), ("ack", "e1")])
        self.assertLess(rig.log.index(("ack", "e1")), rig.log.index(("message", "Ev1")))
        self.assertLess(rig.log.index(("ack", "e2")), rig.log.index(("message", "Ev2")))
        self.assertEqual(rig.opened, [RECORD["app_token"]])

    def test_event_shape(self):
        rig = Rig(self, [FakeSocket([hello(), message("Ev9", "e9", text="yo <@U1>", thread_ts="1.0", bot_id="B7")])]).run()
        self.assertEqual(rig.events, [{"event_id": "Ev9", "team_id": "T1", "channel_id": "D1", "channel_type": "im",
                                       "user_id": "U2", "text": "yo <@U1>", "ts": "1.5", "thread_ts": "1.0", "bot": True,
                                       "subtype": None}])

    def test_normalize_ignores_other_events_and_keeps_group_types(self):
        self.assertIsNone(listener.normalize({"event_id": "E", "event": {"type": "reaction_added"}}))
        self.assertIsNone(listener.normalize({"event": {"type": "message"}}))
        self.assertIsNone(listener.normalize(None))
        for kind in ("im", "mpim", "channel", "group"):
            got = listener.normalize({"event_id": "E", "event": {"type": "message", "channel_type": kind, "channel": "C1"}})
            self.assertEqual(got["channel_type"], kind)
        self.assertTrue(listener.normalize({"event_id": "E", "event": {"type": "message", "subtype": "bot_message"}})["bot"])

    def test_redelivered_event_reaches_on_message_once_and_is_still_acknowledged(self):
        socket = FakeSocket([hello(), message("Ev1", "a"), message("Ev1", "b"), message("Ev2", "c")])
        rig = Rig(self, [socket], max_sleeps=1).run()
        self.assertEqual([e["event_id"] for e in rig.events], ["Ev1", "Ev2"])
        self.assertEqual([item["envelope_id"] for item in socket.sent], ["a", "b", "c"])

    def test_dedupe_survives_a_reconnect(self):
        rig = Rig(self, [FakeSocket([hello(), message("Ev1", "a"), disconnect()]),
                         FakeSocket([hello(), message("Ev1", "b")])]).run()
        self.assertEqual([e["event_id"] for e in rig.events], ["Ev1"])

    def test_exception_in_on_message_does_not_end_the_loop(self):
        rig = Rig(self, [FakeSocket([hello(), message("Ev1", "a"), message("Ev2", "b")])])
        seen = []

        def flaky(event):
            seen.append(event["event_id"])
            raise RuntimeError("boom xoxp-SECRETUSER")
        rig.listener.on_message = flaky
        rig.run()
        self.assertEqual(seen, ["Ev1", "Ev2"])
        self.assertNotIn("SECRET", json.dumps(rig.listener.state()))

    def test_a_message_the_host_was_too_busy_to_store_is_handed_over_again(self):
        rig = Rig(self, [FakeSocket([hello(), message("Ev1", "a"), message("Ev2", "b"), TimeoutError()])])
        busy, tried = [True, True], []

        def store_note(event):
            tried.append(event["event_id"])
            if busy:
                busy.pop()
                raise DomainError("busy", "Operational storage is busy", retryable=True)
            rig.events.append(event)
        rig.listener.on_message = store_note
        rig.run()
        self.assertEqual(tried, ["Ev1", "Ev1", "Ev1", "Ev2"])
        self.assertEqual([event["event_id"] for event in rig.events], ["Ev1", "Ev2"])

    def test_a_refused_message_is_not_handed_over_again(self):
        rig = Rig(self, [FakeSocket([hello(), message("Ev1", "a"), TimeoutError()])])
        tried = []

        def refuse(event):
            tried.append(event["event_id"])
            raise DomainError("validation_error", "No")
        rig.listener.on_message = refuse
        rig.run()
        self.assertEqual(tried, ["Ev1"])

    def test_garbage_frames_are_skipped(self):
        rig = Rig(self, [FakeSocket(["not json", "[1]", "null", hello(), message("Ev1", "a")])]).run()
        self.assertEqual(len(rig.events), 1)

    def test_hello_sets_connected_state_and_since(self):
        rig = Rig(self, [FakeSocket([hello()], then="quiet")])
        rig.listener._clock = lambda: NS(isoformat=lambda: "2026-11-29T10:00:00+00:00")
        states = []
        original = rig.listener._serve

        def watch(socket):
            socket.script.append(message("Ev1", "a"))
            rig.listener.on_message = lambda event: (states.append(rig.listener.state()), rig.listener._stop.set())
            return original(socket)
        rig.listener._serve = watch
        rig.run()
        self.assertEqual(states, [{"connected": True, "last_error": None, "since": "2026-11-29T10:00:00+00:00"}])
        self.assertFalse(rig.listener.state()["connected"])


class Reconnecting(unittest.TestCase):
    def test_disconnect_envelope_reconnects_with_a_fresh_address(self):
        rig = Rig(self, [FakeSocket([hello(), disconnect()]), FakeSocket([hello(), message("Ev1", "a")])]).run()
        self.assertEqual(rig.connected_to[:2], ["wss://example/1", "wss://example/2"])
        self.assertEqual(rig.opened[:2], [RECORD["app_token"]] * 2)
        self.assertEqual([e["event_id"] for e in rig.events], ["Ev1"])

    def test_disconnect_is_acknowledged_when_it_has_an_id(self):
        first = FakeSocket([hello(), json.dumps({"envelope_id": "d1", "type": "disconnect"})])
        Rig(self, [first]).run()
        self.assertEqual(first.sent, [{"envelope_id": "d1"}])

    def test_dropped_socket_backs_off_one_two_four_and_resets_after_hello(self):
        rig = Rig(self, [FakeSocket([]), FakeSocket([]), FakeSocket([]), FakeSocket([hello()]), FakeSocket([])],
                  max_sleeps=5).run()
        self.assertEqual(rig.sleeps[:3], [1, 2, 4])
        self.assertEqual(rig.sleeps[3], 1)            # a connection that said hello resets the delay
        self.assertEqual(rig.sleeps[4], 2)            # and doubling resumes from there
        self.assertEqual(rig.listener.state()["last_error"], "unreachable")

    def test_backoff_stops_doubling_at_sixty(self):
        rig = Rig(self, [FakeSocket([]) for _ in range(12)], max_sleeps=11).run()
        self.assertEqual(rig.sleeps, [1, 2, 4, 8, 16, 32, 60, 60, 60, 60, 60])

    def test_unreachable_slack_backs_off_and_sets_a_fixed_word(self):
        rig = Rig(self, max_sleeps=3)
        rig.fail_open = DomainError("operation_unavailable", "Slack could not be reached.", retryable=True)
        rig.run()
        self.assertEqual(rig.sleeps, [1, 2, 4])
        self.assertEqual(rig.listener.state(), {"connected": False, "last_error": "unreachable", "since": None})
        self.assertEqual(rig.connected_to, [])

    def test_unexpected_exception_text_never_reaches_state(self):
        rig = Rig(self, max_sleeps=1)
        rig.fail_open = RuntimeError("failed with xapp-1-SECRETAPP")
        rig.run()
        self.assertEqual(rig.listener.state()["last_error"], "unreachable")
        self.assertNotIn("SECRET", json.dumps(rig.listener.state()))

    def test_rate_limit_waits_at_least_retry_after(self):
        rig = Rig(self, max_sleeps=1)
        rig.fail_open = DomainError("slack_rate_limited", "slow down", retryable=True, details={"retry_after": 30})
        rig.run()
        self.assertEqual(rig.sleeps, [30])
        self.assertEqual(rig.listener.state()["last_error"], "rate_limited")

    def test_reconnect_required_on_open_stops_the_loop_until_next_start(self):
        rig = Rig(self)
        rig.fail_open = DomainError("slack_reconnect_required", "keys dead")
        rig.run()
        self.assertEqual(rig.sleeps, [])
        self.assertEqual(rig.opened, [RECORD["app_token"]])
        self.assertEqual(rig.listener.state()["last_error"], "reconnect_required")
        rig.fail_open = None
        rig.sockets.append(FakeSocket([hello()], then="quiet"))
        rig.listener.start()
        deadline = time.monotonic() + 5
        while not rig.listener.state()["connected"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(rig.listener.state()["connected"])
        self.assertIsNone(rig.listener.state()["last_error"])
        rig.listener.stop()

    def test_failed_connect_is_retried(self):
        rig = Rig(self, [FakeSocket([hello(), message("Ev1", "a")])], max_sleeps=3)
        original = rig.connect
        attempts = []

        def flaky(url):
            attempts.append(url)
            if len(attempts) == 1:
                raise OSError("refused")
            return original(url)
        rig.listener._connect = flaky
        rig.run()
        self.assertEqual(rig.sleeps[0], 1)
        self.assertEqual(len(rig.events), 1)

    def test_send_failure_on_ack_reconnects(self):
        class Broken(FakeSocket):
            def send(self, text):
                raise ConnectionError("gone")
        rig = Rig(self, [Broken([hello(), message("Ev1", "a")]), FakeSocket([hello(), message("Ev1", "a")])]).run()
        self.assertEqual(rig.sleeps[:1], [1])
        self.assertEqual(len(rig.connected_to), 3)  # third attempt ends the script


class Stopping(unittest.TestCase):
    def real(self, sockets):
        rig = Rig(self, sockets)
        rig.listener._sleep = None   # real, stop-aware waiting
        return rig

    def test_stop_returns_within_its_timeout_while_the_socket_is_quiet(self):
        rig = self.real([FakeSocket([hello()], then="quiet")])
        rig.listener.start()
        deadline = time.monotonic() + 5
        while not rig.listener.state()["connected"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(rig.listener.running())
        began = time.monotonic()
        rig.listener.stop(timeout=3)
        self.assertLess(time.monotonic() - began, 3)
        self.assertFalse(rig.listener.running())
        self.assertFalse(rig.listener.state()["connected"])

    def test_stop_closes_a_socket_that_blocks_in_recv(self):
        gate = threading.Event()

        class Blocking(FakeSocket):
            def recv(self, timeout=None):
                gate.wait(30)   # ignores its timeout: only close() frees it
                raise ConnectionError("closed")

            def close(self):
                gate.set()
        rig = self.real([Blocking([])])
        rig.listener.start()
        deadline = time.monotonic() + 5
        while not rig.connected_to and time.monotonic() < deadline:
            time.sleep(0.01)
        began = time.monotonic()
        rig.listener.stop(timeout=3)
        self.assertLess(time.monotonic() - began, 3)
        self.assertFalse(rig.listener.running())

    def test_stop_interrupts_a_backoff_wait(self):
        rig = self.real([])
        rig.fail_open = DomainError("operation_unavailable", "down", retryable=True)
        rig.listener.start()
        deadline = time.monotonic() + 5
        while len(rig.opened) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        began = time.monotonic()
        rig.listener.stop(timeout=3)
        self.assertLess(time.monotonic() - began, 1)
        self.assertFalse(rig.listener.running())

    def test_stop_before_start_and_twice_is_harmless(self):
        rig = Rig(self, record=None)
        rig.listener.stop()
        rig.listener.stop()

    def test_running_thread_end_to_end_delivers_a_message(self):
        got = threading.Event()
        rig = self.real([FakeSocket([hello(), message("Ev1", "a")], then="quiet")])
        rig.listener.on_message = lambda event: (rig.events.append(event), got.set())
        rig.listener.start()
        self.assertTrue(got.wait(5))
        rig.listener.start()   # already running: no second thread
        self.assertEqual(sum(t.name == "slack-listener" for t in threading.enumerate()), 1)
        rig.listener.stop(timeout=3)
        self.assertEqual(len(rig.events), 1)


if __name__ == "__main__":
    unittest.main()
