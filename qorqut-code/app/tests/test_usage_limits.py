"""A reached usage limit: what is held, who tries again and when, and what the owner is told (``account_state``,
``native_chat/usage_limits.py``)."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import

from qorqut import account_state
from qorqut.managed_runtime import manager
from qorqut.native_chat.usage_limits import CARRY_ON, UsageLimits

from private_thread_runtime import build_runtime

ONE, TWO = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
START = datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)
RESET = START + timedelta(hours=9)


def refused(agent, at, resets=RESET, provider="claude"):
    account_state.observe_turn(provider, "usage_limit", resets and resets.isoformat(), None, at, "error", agent_id=agent)


def completed(agent, at, provider="claude"):
    account_state.observe_turn(provider, None, None, None, at, "completed", agent_id=agent)


class Limits(unittest.TestCase):
    def setUp(self):
        account_state.reset_for_tests()
        self.addCleanup(account_state.reset_for_tests)


class HeldAgents(Limits):
    def test_an_agent_is_held_until_a_later_turn_of_it_gets_through(self):
        refused(ONE, START)
        completed(TWO, START + timedelta(minutes=5))              # another agent, perhaps on another model
        completed(ONE, START - timedelta(minutes=5))
        self.assertTrue(account_state.held(ONE))
        self.assertFalse(account_state.held(TWO))
        self.assertFalse(account_state.limit("claude", START + timedelta(minutes=6))["reached"])
        refused(ONE, START)                                       # the same turn, read again: Settings does not flicker
        self.assertFalse(account_state.limit("claude", START + timedelta(minutes=6))["reached"])
        completed(ONE, START + timedelta(hours=1))
        self.assertFalse(account_state.held(ONE))
        refused(ONE, START)
        self.assertFalse(account_state.held(ONE))

    def test_messages_the_client_dropped_end_neither_the_limit_nor_the_hold(self):
        host = SimpleNamespace(record={"client": "claude", "state": "ready"})
        soon = datetime.now(timezone.utc)

        def ended(minutes, outcomes):
            at = (soon + timedelta(minutes=minutes)).isoformat()
            last = {"status": "completed", "outcomes": outcomes, "finished_at": at}
            manager.feed_account_state(ONE, manager.view_of(host, {"client": "claude", "phase": "idle", "last_turn_status": "completed",
                                                                   "last_turn": last}))
        refused(ONE, soon, soon + timedelta(hours=9))
        ended(1, {TWO: "dropped"})
        self.assertTrue(account_state.held(ONE))
        self.assertTrue(account_state.limit("claude")["reached"])
        ended(2, {TWO: "dropped", ONE: "completed"})              # one of them was answered
        self.assertFalse(account_state.held(ONE))
        self.assertFalse(account_state.limit("claude")["reached"])

    def test_a_running_turn_ends_the_hold_once_the_model_answers_in_it(self):
        refused(ONE, START)
        began = START + timedelta(hours=1)
        account_state.working(ONE, began.isoformat(), None)
        account_state.working(ONE, began.isoformat(), (START - timedelta(hours=1)).isoformat())
        account_state.working(ONE, (START - timedelta(hours=1)).isoformat(), (START + timedelta(seconds=1)).isoformat())
        self.assertTrue(account_state.held(ONE))
        account_state.working(ONE, began.isoformat(), (began + timedelta(seconds=9)).isoformat())
        self.assertFalse(account_state.held(ONE))

    def test_one_agent_finds_out_whether_the_limit_is_over_and_the_others_follow(self):
        refused(ONE, START)
        refused(TWO, START + timedelta(minutes=1))
        self.assertEqual(account_state.due(START + timedelta(minutes=30)), [])
        early = START + timedelta(minutes=62)
        self.assertEqual(account_state.due(early), [ONE])         # a limit can end before the time that was named
        self.assertEqual(account_state.due(early + timedelta(minutes=10)), [])
        refused(ONE, early + timedelta(seconds=5))
        self.assertEqual(account_state.due(RESET - timedelta(minutes=1)), [TWO])
        refused(TWO, RESET - timedelta(seconds=50))
        self.assertEqual(account_state.due(RESET), [ONE])
        completed(ONE, RESET + timedelta(seconds=20))
        self.assertEqual(account_state.due(RESET + timedelta(seconds=30)), [TWO])

    def test_a_message_of_the_owner_is_tried_at_once(self):
        refused(ONE, START)
        account_state.ask(ONE)
        self.assertEqual(account_state.due(START + timedelta(minutes=1)), [ONE])
        self.assertEqual(account_state.due(START + timedelta(minutes=2)), [])


class CarryingOn(Limits):
    def setUp(self):
        super().setUp()
        self.sent, self.reopened, self.open, self.on = [], [], True, True
        managed = SimpleNamespace(snapshot=lambda agent: {"phase": "idle"}, handle=lambda agent: object() if self.open else None,
                                  first_message_uuid=lambda agent, key, text: key,
                                  send_first=lambda agent, text, key, deadline: self.sent.append((agent, text)))
        opener = SimpleNamespace(wakeable=lambda agent: self.on,
                                 restart=lambda profile, text, key: self.reopened.append((profile["agent_id"], text)))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        chat = SimpleNamespace(managed=managed, opener=opener, runtime=SimpleNamespace(paths=SimpleNamespace(runtime=Path(directory.name))),
                               database=SimpleNamespace(read=lambda: nullcontext(SimpleNamespace(connection=None))),
                               session_work=SimpleNamespace(later=lambda kind, work: work()))
        patcher = mock.patch("qorqut.native_chat.store.active_profile",
                             lambda connection, agent, paths: {"agent_id": agent, "profile_json": "{}"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = RESET
        self.limits = UsageLimits(chat, clock=lambda: self.now)
        refused(ONE, START)

    def test_an_open_session_gets_the_notice_and_a_closed_one_is_opened_with_it(self):
        self.limits.step()
        self.limits.step()
        self.assertEqual((self.sent, self.reopened), ([(ONE, CARRY_ON)], []))
        self.open, self.now = False, RESET + timedelta(minutes=6)
        self.limits.step()
        self.assertEqual((len(self.sent), self.reopened), (1, [(ONE, CARRY_ON)]))

    def test_an_agent_that_is_off_is_left_alone(self):
        self.on = False
        self.limits.step()
        self.assertEqual((self.sent, self.reopened, account_state.held(ONE)), ([], [], None))


class OwnerNotices(Limits):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        runtime.application.policy.context_for = lambda principal, **kwargs: runtime.owner
        self.now = START
        runtime.reminders.clock = lambda: self.now
        self.limits = self.service()

    def service(self):
        return UsageLimits(SimpleNamespace(runtime=self.runtime), clock=lambda: self.now)

    def apply(self, after=timedelta(0)):
        self.now += after
        with self.runtime.database.transaction(operation="test.limits") as uow:
            self.limits.apply(uow)

    def reminders(self):
        with self.runtime.database.read() as uow:
            return [(row["text"], row["status"]) for row in uow.connection.execute(
                "SELECT r.text, s.status FROM reminders r JOIN schedules s ON s.id=r.id ORDER BY r.created_at")]

    def test_many_refusals_and_a_restart_are_one_message_and_one_more_when_work_goes_on(self):
        for number in range(24):
            refused((ONE, TWO)[number % 2], self.now, RESET + timedelta(seconds=number))
            self.apply(timedelta(minutes=20))
            if number == 12:
                account_state.reset_for_tests()                   # the service starts again: its memory is empty
                self.limits = self.service()
                self.apply()
                self.assertTrue(account_state.held(ONE) and account_state.held(TWO))
        [(text, status)] = self.reminders()
        self.assertIn("Claude Code has reached its usage limit until ", text)
        self.assertEqual(status, "active")
        completed(ONE, self.now)
        self.apply(timedelta(seconds=5))
        self.assertEqual(len(self.reminders()), 1)                # the other agent is tried first
        completed(TWO, self.now)
        self.apply(timedelta(seconds=5))
        self.apply(timedelta(hours=1))
        (_, first), (text, second) = self.reminders()
        self.assertEqual((first, second), ("ended", "active"))
        self.assertIn("Claude Code works again", text)

    def test_the_next_limit_is_told_again(self):
        refused(ONE, self.now)
        self.apply()
        self.now = RESET + timedelta(minutes=1)
        refused(ONE, self.now, RESET + timedelta(hours=5))
        self.apply()
        self.assertEqual([status for _, status in self.reminders()], ["ended", "active"])

    def test_a_change_of_account_withdraws_the_message(self):
        refused(ONE, self.now)
        self.apply()
        account_state.clear_limit("claude", self.now + timedelta(minutes=1))
        self.apply(timedelta(minutes=2))
        self.assertEqual([status for _, status in self.reminders()], ["ended"])


if __name__ == "__main__":
    unittest.main()
