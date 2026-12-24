"""Two rules of the Socket Mode listener under the extension contract: an event that names another workspace than the connected
one is acknowledged and dropped (the app key does not say which workspace it belongs to, so the events do), and a refused
authentication ends the loop and is told to the host once, which shows it as needing attention."""
import json
import logging
import threading
import time
import unittest

from qorqut_operations.contracts import DomainError

from test_slack_listener import RECORD, FakeSocket, Rig, hello


def event(team_id, event_id="Ev1", envelope="e1", **extra):
    """An ``events_api`` envelope for a direct message whose payload names ``team_id`` (None: no team at all)."""
    inner = {"type": "message", "channel": "D1", "channel_type": "im", "user": "U2", "text": "hi", "ts": "1.5", **extra}
    payload = {"event_id": event_id, "event": inner}
    if team_id is not None:
        payload["team_id"] = team_id
    return json.dumps({"envelope_id": envelope, "type": "events_api", "accepts_response_payload": False, "payload": payload})


class OtherWorkspaceTest(unittest.TestCase):
    def test_an_event_for_another_workspace_is_acknowledged_and_never_reaches_on_message(self):
        rig = Rig(self, [FakeSocket([hello(), event("T9", "Ev1", "a"), event(RECORD["team_id"], "Ev2", "b")])]).run()
        self.assertEqual([item["event_id"] for item in rig.events], ["Ev2"])
        self.assertEqual([item for item in rig.log if item[0] == "ack"], [("ack", "a"), ("ack", "b")])

    def test_an_event_that_names_no_workspace_is_delivered_as_before(self):
        rig = Rig(self, [FakeSocket([hello(), event(None, "Ev1", "a")])]).run()
        self.assertEqual([item["event_id"] for item in rig.events], ["Ev1"])

    def test_the_drop_is_logged_by_kind_only(self):
        rig = Rig(self, [FakeSocket([hello(), event("T9", "EvSECRET", "a", text="private words", user="U2SECRET")])])
        with self.assertLogs("qorqut_slack.listener", level=logging.INFO) as logged:
            rig.run()
        self.assertEqual(rig.events, [])
        text = "\n".join(logged.output)
        self.assertIn("another workspace", text)
        for secret in ("T9", "EvSECRET", "private words", "U2SECRET", "D1", RECORD["app_token"], RECORD["user_token"]):
            self.assertNotIn(secret, text)

    def test_a_dropped_event_is_not_remembered_so_it_cannot_hide_a_real_one_with_the_same_id(self):
        rig = Rig(self, [FakeSocket([hello(), event("T9", "Ev1", "a"), event(RECORD["team_id"], "Ev1", "b")])]).run()
        self.assertEqual([item["event_id"] for item in rig.events], ["Ev1"])


class RefusedAuthenticationTest(unittest.TestCase):
    def refused(self, rig):
        told = []
        rig.listener.on_reconnect_required = lambda: told.append(threading.current_thread().name)
        rig.fail_open = DomainError("slack_reconnect_required", "keys dead")
        return told

    def test_a_refused_authentication_ends_the_loop_and_tells_the_host_once(self):
        rig = Rig(self)
        told = self.refused(rig)
        rig.run()
        self.assertEqual(len(told), 1)
        self.assertEqual(rig.sleeps, [])
        self.assertEqual(rig.opened, [RECORD["app_token"]])
        self.assertEqual(rig.listener.state()["last_error"], "reconnect_required")

    def test_other_failures_do_not_tell_the_host(self):
        rig = Rig(self, max_sleeps=2)
        told = self.refused(rig)
        rig.fail_open = DomainError("operation_unavailable", "down", retryable=True)
        rig.run()
        self.assertEqual(told, [])

    def test_a_host_that_fails_when_told_does_not_hurt_the_listener(self):
        rig = Rig(self)

        def broken():
            raise RuntimeError(RECORD["user_token"])
        rig.listener.on_reconnect_required = broken
        rig.fail_open = DomainError("slack_reconnect_required", "keys dead")
        rig.run()
        self.assertEqual(rig.listener.state()["last_error"], "reconnect_required")
        self.assertFalse(rig.listener.running())

    def test_with_no_host_to_tell_it_still_ends_the_loop(self):
        rig = Rig(self)
        rig.fail_open = DomainError("slack_reconnect_required", "keys dead")
        rig.run()
        self.assertEqual(rig.listener.state()["last_error"], "reconnect_required")
        deadline = time.monotonic() + 0.2
        while rig.listener.running() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(rig.listener.running())


if __name__ == "__main__":
    unittest.main()
