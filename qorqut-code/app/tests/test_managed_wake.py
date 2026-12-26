"""The one session opener and the off state (stage 1 of the managed cutover): every input source wakes an agent that is asleep and on,
none opens one that is off, and a failed open leaves the input waiting exactly as it was.

Runs over ``test_managed_chat_send``'s fakes: the real probe, registry, arbiter and opener, a fake managed runtime that "starts" when
``ensure_open`` is called. Wakes run inline (the opener's ``spawn`` is replaced) so nothing here is timing dependent. The real host
process is ``test_managed_end_to_end``.
"""

from datetime import datetime, timezone
from pathlib import Path
import json
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError
from qorqut_operations.inbox_nudges import InboxNudges, schema as nudge_schema
from qorqut import account_state
from qorqut.composition.compactions import SCHEMA as COMPACTION_SCHEMA

from qorqut.agents import activity as activity_module
from qorqut.bootstrap import compaction_opening
from qorqut.native_chat import briefing, liveness, nudges, store
from qorqut.native_chat.arbiter import SESSION_STARTING
from qorqut.native_chat.contracts import (InputRequest, RESULT_DEFERRED, TYPE_DIRECT, TYPE_NUDGE, TYPE_TELEGRAM)
from qorqut.managed_runtime import clients
from qorqut.native_chat.opener import FAILURES, OpenFailures, START_TEXT, WAKE_TEXT

from test_managed_chat_send import AGENT, CONVERSATION, OPEN_VIEW, OWNER, ChatCase, Sleeper


class WakeCase(ChatCase):
    def setUp(self):
        super().setUp()
        for statement in COMPACTION_SCHEMA:
            self.db.connection.execute(statement)
        self.runtime.compaction_handoff = SimpleNamespace(rows=self.handoff)
        self.opener = self.chat.opener
        self.opener._spawn = lambda target, *args: target(*args)  # inline: the wake is finished when the call returns
        self.addCleanup(FAILURES._streaks.clear) if hasattr(FAILURES, "_streaks") else None
        self.host_starts()
        self.delivered = []
        self.adapter.submit = self.submit
        self.adapter.name = "managed"

    @staticmethod
    def handoff(uow, agent_id):
        def newest(where):
            found = uow.connection.execute(
                f"SELECT * FROM compactions WHERE agent_id=? AND opened_at IS {where} "
                "ORDER BY requested_at DESC,rowid DESC LIMIT 1", (agent_id,)).fetchone()
            if found is None:
                return None
            result = dict(found)
            for field in ("request_json", "filing_json", "opened_json"):
                if result.get(field):
                    result[field] = json.loads(result[field])
            return result
        return newest("NULL"), newest("NOT NULL")

    def submit(self, profile, session, text, **options):
        from qorqut.native_chat.contracts import OwnerInputOutcome
        options['checkpoint']()
        self.delivered.append(text)
        return OwnerInputOutcome("submitted", "accepted_by_host", {"adapter": "managed", "client": "claude", "transport": "managed",
                                                                    "message_uuid": "u", "queued": True})

    def owner_row(self, state="running"):
        """An agent that has bound a session before has an owner row (it is never deleted); ``state`` is its recorded intent."""
        self.db.adopt(self.client.pid, self.client.started)
        self.db.connection.execute("UPDATE native_session_owners SET desired_state=? WHERE agent_id=?", (state, AGENT))
        self.db.connection.commit()
        self.managed.running = False  # adopting is not a running host: the session is asleep
        self.marker = None
        self.managed.view = dict(__import__("qorqut.managed_runtime.manager", fromlist=["CLOSED_VIEW"]).CLOSED_VIEW)

    def desired(self):
        return self.opener.desired(AGENT)

    def request(self, kind, key="k-0000000000001", text="hello"):
        return InputRequest(AGENT, kind, key, text, wait=False)


class OnOffTests(WakeCase):
    def test_an_agent_that_never_bound_is_on_and_has_nothing_to_record(self):
        self.assertIsNone(self.desired())
        self.assertFalse(self.opener.is_off(AGENT))
        self.assertTrue(self.opener.wakeable(AGENT))
        self.assertFalse(self.opener.turn_off(AGENT))

    def test_end_session_turns_the_agent_off_and_closes_it(self):
        pin = self.open()
        self.assertEqual(self.chat.close(OWNER, AGENT), {"closing": True} if self.managed.reply.get("closing", True) else {})
        self.assertEqual(self.desired(), "stopped")
        self.assertIn(("close", AGENT, "graceful"), self.managed.calls)
        self.assertTrue(self.chat.session_view(self.profile(), store.live_session(self.db.connection, AGENT))["managed"]["off"])

    def test_a_close_that_fails_leaves_the_agent_on(self):
        self.open()
        self.managed.error = DomainError("operation_failed", "no")
        with self.assertRaises(Exception):
            self.chat.close(OWNER, AGENT)
        self.assertEqual(self.desired(), "running")

    def test_the_owners_chat_message_turns_an_off_agent_on_and_opens_it(self):
        self.owner_row("stopped")
        result = self.chat.send(OWNER, AGENT, "come back", "key-on-000000001")
        self.assertEqual(self.managed.opened, [AGENT])
        self.assertEqual(self.desired(), "running")
        self.assertEqual(result["binding"]["transport"], "managed")

    def test_idle_close_service_restart_and_a_crashed_host_change_nothing(self):
        self.owner_row("running")
        for view in ({"open": False, "state": "closed", "phase": "closed"}, DomainError("host_unreachable", "gone")):
            self.managed.view = view
            self.chat.session_view(self.profile(), None)
            self.assertEqual(self.desired(), "running")


class OpenerUnitTests(WakeCase):
    def test_an_off_agent_is_not_woken_and_nothing_starts(self):
        self.owner_row("stopped")
        with self.assertRaises(DomainError) as refused:
            self.opener.wake(self.profile(), "inbox")
        self.assertEqual(refused.exception.code, "session_closed")
        self.assertEqual(self.managed.opened, [])

    def test_an_agent_at_its_usage_limit_is_not_woken_for_what_can_wait(self):
        account_state.reset_for_tests()
        self.addCleanup(account_state.reset_for_tests)
        account_state.observe_turn("claude", "usage_limit", None, None, datetime.now(timezone.utc), "error", agent_id=AGENT)
        self.owner_row()
        for source in ("inbox", "attention", "chat"):
            with self.assertRaises(DomainError):
                self.opener.wake(self.profile(), source)
        self.assertEqual(self.managed.opened, [])
        self.assertEqual(self.opener.wake(self.profile(), "telegram"), "waking")

    def test_an_asleep_agent_is_opened_with_the_neutral_notice_never_with_the_inputs_text(self):
        self.owner_row()
        self.assertEqual(self.opener.wake(self.profile(), "inbox"), "waking")
        self.assertEqual(self.managed.opened, [AGENT])
        self.assertTrue(WAKE_TEXT.startswith("<qorqut-wake>"))
        for agent, text, uuid in self.managed.first:
            self.assertEqual(text, WAKE_TEXT)

    def test_ordubashys_start_of_an_agent_opens_it_with_the_fixed_line_inside_the_notice_tag(self):
        self.owner_row()
        self.managed.on_open, self.managed.on_first = None, self.bring_up      # the session binds when it is sent its first text
        self.assertEqual(self.opener.wake(self.profile(), "ordubashy", wait=True, force=True), "live")
        self.assertEqual([text for _, text, _ in self.managed.first], [START_TEXT])
        self.assertTrue(START_TEXT.startswith("<qorqut-wake>"), "Chat shows it as an internal notice, not as the owner's words")
        self.assertIn(clients.TAKE_UP_WORK, START_TEXT)
        self.assertEqual(clients.TAKE_UP_WORK, "Take up your work: read your Todo and inbox and continue.")

    def test_a_wake_sends_the_notice_at_once_and_no_role_command(self):
        self.owner_row()
        self.managed.on_open, self.managed.on_first = None, self.bring_up      # the session binds when it is sent its first text
        self.opener.wake(self.profile(), "inbox", wait=True)
        self.assertEqual([text for _, text, _ in self.managed.first], [WAKE_TEXT])
        self.assertNotIn("role", WAKE_TEXT.lower())
        self.assertEqual(len(self.managed.first), 1)

    def test_attention_wake_explains_the_todo_reminder(self):
        self.owner_row()
        self.managed.on_open, self.managed.on_first = None, self.bring_up
        self.opener.wake(self.profile(), "attention", wait=True)
        self.assertEqual([text for _, text, _ in self.managed.first], [
            '<qorqut-wake>\nQorqut started this session because you hold unfinished work on your Todo. '
            'The reminder is delivered next; handle it when it arrives. This notice needs no reply.\n</qorqut-wake>'])

    def test_an_opened_session_that_is_live_before_its_first_message_is_still_sent_it_once(self):
        """A helper's brief: nothing else would ever send it."""
        self.owner_row()      # the session is live as soon as its host is up
        self.opener.open(self.profile(), "the brief", "key-brief-000001")
        self.assertEqual([text for _, text, _ in self.managed.first], ["the brief"])

    def test_a_wake_of_an_open_agent_opens_nothing(self):
        self.open()
        self.assertEqual(self.opener.wake(self.profile(), "inbox", wait=True), "live")
        self.assertEqual(self.managed.opened, [])

    def test_a_wake_does_not_open_the_conversation_a_filed_handoff_is_replacing(self):
        """That conversation is about to be closed: a wake would resume it and the close would then stop the turn it started.
        The input waits for the fresh conversation, which delivers it by its own claim."""
        self.owner_row()
        self.runtime.compaction = SimpleNamespace(replacing=lambda agent_id: True)
        with self.assertRaises(DomainError) as refused:
            self.opener.wake(self.profile(), "inbox", wait=True)
        # The opener's ``session_starting`` reaches a wake's caller as ``binding_not_ready``, as an opening that waits for its
        # successor already does (``chat._OPEN_REFUSALS``).
        self.assertEqual(refused.exception.code, "binding_not_ready")
        self.assertTrue(refused.exception.retryable)             # the source comes back; it is no alarm
        self.assertEqual((self.managed.opened, self.managed.first), ([], []))

    def test_a_failed_open_is_refused_with_its_code_recorded_and_paced(self):
        self.owner_row()
        self.managed.open_error = SimpleNamespace  # replaced below
        from qorqut.managed_runtime.manager import ManagedError
        self.managed.open_error = ManagedError("cli_unavailable", "Claude Code is not installed")
        with self.assertRaises(DomainError) as first:
            self.opener.wake(self.profile(), "inbox", wait=True)
        self.assertEqual(first.exception.code, "cli_unavailable")
        # the next ask is refused at once with the same code and does not reach the host again (nothing spins)
        before = len(self.managed.opened)
        with self.assertRaises(DomainError) as second:
            self.opener.wake(self.profile(), "inbox", wait=True)
        self.assertEqual(second.exception.code, "cli_unavailable")
        self.assertEqual(len(self.managed.opened), before)
        self.assertEqual(FAILURES.streak(AGENT)[0], "cli_unavailable")

    def test_a_successful_wake_is_not_repeated_within_the_spacing(self):
        self.owner_row()
        self.assertEqual(self.opener.wake(self.profile(), "inbox", wait=True), "live")
        self.managed.running = False
        self.marker = None
        with self.assertRaises(DomainError):
            self.opener.wake(self.profile(), "inbox", wait=True)
        self.assertEqual(self.managed.opened, [AGENT])

    def test_a_wake_while_another_open_runs_does_not_start_a_second_one(self):
        self.owner_row()
        lock = self.opener._lock(AGENT)
        lock.acquire()
        self.addCleanup(lock.release)
        self.assertEqual(self.opener.wake(self.profile(), "inbox"), "waking")
        self.assertEqual(self.managed.opened, [])

    def test_without_a_managed_runtime_nothing_is_woken(self):
        self.chat.managed = None
        with self.assertRaises(DomainError):
            self.opener.wake(self.profile(), "inbox")
        self.assertFalse(self.opener.wakeable(AGENT))


OLD = "22222222-2222-4222-8222-222222222222"
HANDOFF = "<qorqut-handoff>\nwhere things stand\n</qorqut-handoff>"


class ReplaceTests(WakeCase):
    """``SessionOpener.replace``: Qorqbot's own compaction closes a conversation and opens a fresh one in its place."""

    def setUp(self):
        super().setUp()
        self.owner_row()
        self.order = []
        self.managed.host = SimpleNamespace(record={"session_id": OLD})        # the conversation to be replaced is running
        self.managed.close = self.close
        self.managed.on_open = self.fresh
        self.came_up = CONVERSATION

    def close(self, agent_id, mode="graceful"):
        self.order.append(("close", mode))
        self.managed.host = None
        return True

    def fresh(self):
        self.order.append("open")
        self.bring_up()
        self.managed.host = SimpleNamespace(record={"session_id": self.came_up})

    def compose(self):
        self.order.append("compose")
        return HANDOFF

    def replace(self, **options):
        return self.opener.replace(self.profile(), OLD, self.compose, "compaction:row-1", **options)

    def refused(self, **options):
        with self.assertRaises(DomainError) as refused:
            self.replace(**options)
        return refused.exception.code

    def untouched(self):
        """Neither the pacing of wakes nor the streak of failed opens knows about a replacement."""
        return (self.opener._cool, self.opener._streak, FAILURES.streak(AGENT)) == ({}, {}, None)

    def test_the_conversation_is_closed_and_a_fresh_one_gets_the_text_all_under_the_agents_flight(self):
        during = []

        def compose():
            # Whatever else would open the agent meanwhile finds an open in progress and starts nothing.
            during.append((self.opener._lock(AGENT).locked(), self.opener.wake(self.profile(), "inbox"), list(self.managed.opened)))
            return self.compose()

        self.assertEqual(self.opener.replace(self.profile(), OLD, compose, "compaction:row-1"), CONVERSATION)
        self.assertEqual(during, [(True, "waking", [])])
        self.assertEqual(self.order, [("close", "graceful"), "compose", "open"])   # the text is written once nothing more can reach
        self.assertEqual(self.managed.open_options[-1]["new_conversation"], True)
        opening = HANDOFF + '\n\n' + briefing.wrap(briefing.POINTER)
        expected = self.managed.first_message_uuid(AGENT, "compaction:row-1", opening)
        self.assertEqual(self.managed.first, [(AGENT, opening, expected)])
        self.assertFalse(self.opener._lock(AGENT).locked())
        self.assertEqual(self.desired(), "running")
        self.assertTrue(self.untouched())

    def test_a_clear_can_replace_an_asleep_agent_without_a_conversation_to_close(self):
        self.managed.host = None
        result = self.opener.replace(self.profile(), None, self.compose, "clear:key-0000001")
        self.assertEqual(result, CONVERSATION)
        self.assertEqual(self.order, ["compose", "open"])
        self.assertEqual(self.managed.open_options[-1]["new_conversation"], True)
        self.assertEqual(self.managed.first[0][1], HANDOFF + '\n\n' + briefing.wrap(briefing.POINTER))

    def test_an_agent_that_is_off_is_refused_and_is_neither_closed_nor_turned_on(self):
        self.owner_row("stopped")
        self.managed.host = SimpleNamespace(record={"session_id": OLD})
        self.assertEqual(self.refused(), "agent_off")
        self.assertEqual((self.order, self.desired(), self.managed.opened), ([], "stopped", []))

    def test_an_agent_the_owner_ended_while_it_was_closing_is_not_opened_again(self):
        def close(agent_id, mode="graceful"):
            self.db.connection.execute("UPDATE native_session_owners SET desired_state='stopped' WHERE agent_id=?", (AGENT,))
            self.db.connection.commit()
            return self.close(agent_id, mode)

        self.managed.close = close
        self.assertEqual(self.refused(), "agent_off")
        self.assertEqual((self.order, self.desired(), self.managed.opened), ([("close", "graceful")], "stopped", []))

    def test_a_fresh_open_that_fails_leaves_the_agent_asleep_and_is_neither_paced_nor_counted(self):
        from qorqut.managed_runtime.manager import ManagedError
        self.managed.open_error = ManagedError("cli_unavailable", "Claude Code is not installed")
        self.assertEqual(self.refused(), "cli_unavailable")
        self.assertEqual((self.managed.host, self.desired(), self.managed.first), (None, "running", []))
        self.assertTrue(self.untouched())
        self.assertFalse(self.opener._lock(AGENT).locked())
        # The next input is not held back by it: it opens the agent the ordinary way.
        self.managed.open_error = None
        self.assertEqual(self.opener.wake(self.profile(), "inbox", wait=True), "live")

    def test_only_the_named_conversation_is_closed_and_another_one_already_running_is_given_the_text(self):
        self.bring_up()
        self.managed.host = SimpleNamespace(record={"session_id": CONVERSATION})   # an earlier try got this far
        self.assertEqual(self.replace(), CONVERSATION)
        self.assertEqual((self.order, self.managed.opened), (["compose"], []))
        self.assertEqual([text for _, text, _ in self.managed.first], [HANDOFF])

    def test_only_the_handoff_replacement_is_let_through_while_an_opening_waits_for_its_successor(self):
        workspace = Path(self.profile()["workspace"])
        (workspace / ".qorqut").mkdir(parents=True)
        compaction_opening.stage(workspace, "handoff", OLD, HANDOFF)
        self.assertEqual(self.refused(), "session_starting")
        self.assertEqual(self.managed.opened, [])
        self.assertEqual(self.replace(handoff=True), CONVERSATION)
        self.assertEqual([text for _, text, _ in self.managed.first], [HANDOFF], "the opening is the first text, and nothing is added")
        self.assertTrue(compaction_opening.waiting(workspace, None), "the opening stays staged: the hook admits it")

    def test_a_host_with_no_conversation_yet_is_not_closed(self):
        self.managed.host = SimpleNamespace(record={})
        self.assertEqual(self.refused(), "session_opening")
        self.assertEqual(self.order, [])

    def test_a_conversation_that_does_not_close_in_time_is_refused_and_nothing_is_opened(self):
        self.managed.close = lambda agent_id, mode="graceful": self.order.append(("close", mode))
        self.assertEqual(self.refused(close_seconds=0.05), "close_timeout")
        self.assertEqual((self.order, self.managed.opened), ([("close", "graceful")], []))

    def test_a_host_that_cannot_be_verified_is_not_taken_for_closed(self):
        self.managed.host_error = RuntimeError("unverified")
        self.assertEqual(self.refused(), "host_unverified")
        self.assertEqual(self.order, [])

    def test_what_came_up_as_the_closed_conversation_is_not_a_replacement(self):
        self.came_up = OLD
        self.assertEqual(self.refused(), "not_replaced")

    def test_a_replacement_waits_for_an_open_in_progress_and_gives_up_like_any_other_open(self):
        lock = self.opener._lock(AGENT)
        lock.acquire()
        self.addCleanup(lock.release)
        from qorqut.native_chat import chat as chat_module
        with mock.patch.object(chat_module, "OPEN_TOTAL_SECONDS", 0.05):
            self.assertEqual(self.refused(), "session_opening")
        self.assertEqual(self.order, [])

    def test_without_a_managed_runtime_nothing_is_replaced(self):
        self.chat.managed = None
        self.assertEqual(self.refused(), "managed_unavailable")


class NotOfferedTests(WakeCase):
    """The Learning Applier (Overseer) is not offered to the owner until Testing mode is on: no input but the owner's opens it."""

    def make_overseer(self, testing=None):
        self.db.connection.execute("INSERT INTO agent_profiles VALUES(?,?)",
                                   (AGENT, '{"role": {"id": "learning-applier"}, "runtime": "claude-code"}'))
        self.db.connection.execute("INSERT INTO installation VALUES('service', ?)", (OWNER,))
        self.db.connection.commit()
        from qorqut.dashboard_preferences import testing_mode
        if testing is not None:
            testing_mode(self.paths.runtime, OWNER, {"enabled": testing})

    def test_an_agent_that_is_not_offered_is_not_woken_by_any_non_owner_input(self):
        self.make_overseer()
        self.assertFalse(self.opener.offered(AGENT))
        self.assertFalse(self.opener.wakeable(AGENT))
        for source in ("inbox", "attention", TYPE_DIRECT, TYPE_NUDGE, "ordubashy-unrelated"):
            with self.subTest(source=source), self.assertRaises(DomainError) as refused:
                self.opener.wake(self.profile(), source)
            self.assertEqual(refused.exception.code, "session_closed")
        self.assertEqual(self.managed.opened, [])

    def test_the_owners_own_inputs_do_not_open_it_either(self):
        self.make_overseer()
        self.assertFalse(self.opener.wakeable(AGENT, owner=True))
        for source in ("telegram", "chat"):
            with self.subTest(source=source), self.assertRaises(DomainError) as refused:
                self.opener.wake(self.profile(), source)
            self.assertEqual(refused.exception.code, "session_closed")
        with self.assertRaises(DomainError):
            self.opener.wake(self.profile(), "inbox", force=True)
        with self.assertRaises(DomainError) as refused:
            self.opener.open(self.profile(), "hi", "key-owner-0000001")
        self.assertEqual(refused.exception.code, "session_closed")
        self.assertEqual(self.managed.opened, [])

    def test_another_agent_is_always_offered_and_wakeable(self):
        self.db.connection.execute("INSERT INTO agent_profiles VALUES(?,?)", (AGENT, '{"role": {"id": "session"}}'))
        self.db.connection.execute("INSERT INTO installation VALUES('service', ?)", (OWNER,))
        self.db.connection.commit()
        self.assertTrue(self.opener.wakeable(AGENT, owner=True))
        self.assertTrue(self.opener.wakeable(AGENT))

    def test_testing_mode_makes_it_an_ordinary_agent_and_turning_it_off_again_stops_waking(self):
        self.make_overseer(testing=True)
        self.assertTrue(self.opener.offered(AGENT))
        self.assertTrue(self.opener.wakeable(AGENT))
        from qorqut.dashboard_preferences import testing_mode
        testing_mode(self.paths.runtime, OWNER, {"enabled": False})
        self.assertFalse(self.opener.wakeable(AGENT))

    def test_one_that_has_had_a_session_before_is_still_not_offered_while_testing_mode_is_off(self):
        self.make_overseer()
        self.owner_row()
        self.assertFalse(self.opener.offered(AGENT))
        with self.assertRaises(DomainError) as refused:
            self.opener.wake(self.profile(), "inbox")
        self.assertEqual(refused.exception.code, "session_closed")
        self.assertEqual(self.managed.opened, [])

    def test_the_arbiter_refuses_every_input_to_a_running_session_while_off_and_delivers_when_on(self):
        self.make_overseer(testing=True)
        self.open()
        from qorqut.dashboard_preferences import testing_mode
        testing_mode(self.paths.runtime, OWNER, {"enabled": False})
        for kind in (TYPE_NUDGE, TYPE_DIRECT, TYPE_TELEGRAM):
            with self.subTest(kind=kind):
                result = self.arbiter.submit(InputRequest(AGENT, kind, f"key-off-{kind}-000001", "hello", wait=False))
                self.assertEqual((result.state, result.reason), (RESULT_DEFERRED, "session_closed"))
        self.assertEqual(self.delivered, [])
        testing_mode(self.paths.runtime, OWNER, {"enabled": True})
        result = self.arbiter.submit(InputRequest(AGENT, TYPE_NUDGE, "key-on-0000000001", "hello", wait=False))
        self.assertNotEqual(result.reason, "session_closed")
        self.assertEqual(len(self.delivered), 1)

    def test_the_nudge_backend_neither_reserves_nor_wakes_for_it_while_off_and_closes_a_running_session(self):
        self.make_overseer(testing=True)
        self.open()
        self.managed.host = object()
        self.managed.calls.clear()
        engine = SimpleNamespace(candidates=lambda ids: list(ids), prepare=mock.Mock(side_effect=RuntimeError("reserved")),
                                 unsettled=lambda states=(): [])
        backend = nudges.NudgeBackend(self.runtime, engine, self.probe, self.registry, self.arbiter, self.locks, opener=self.opener)
        from qorqut.dashboard_preferences import testing_mode
        self.runtime.require_authority = lambda: None
        with mock.patch.object(nudges.store, "observed_agents", return_value=[self.profile()]), \
                mock.patch.object(type(backend), "_run_hook", lambda self: None):
            backend.run_once()                                   # on: the agent is left alone
            self.assertNotIn(("close", AGENT, "graceful"), self.managed.calls)
            self.assertNotEqual(backend.step(self.profile()), "not_offered")
            testing_mode(self.paths.runtime, OWNER, {"enabled": False})
            backend.run_once()                                   # off: no reservation, the session is closed
        self.assertIn(("close", AGENT, "graceful"), self.managed.calls)
        engine.prepare.assert_not_called()
        self.assertEqual(backend.step(self.profile()), "not_offered")
        self.assertEqual(self.opener.desired(AGENT), "running")  # the recorded intent is untouched

    def test_a_worker_that_was_never_started_is_still_woken_by_delegated_work(self):
        self.db.connection.execute("INSERT INTO agent_profiles VALUES(?,?)", (AGENT, '{"role": {"id": "session"}}'))
        self.db.connection.execute("INSERT INTO installation VALUES('service', ?)", (OWNER,))
        self.db.connection.commit()
        self.assertTrue(self.opener.offered(AGENT))
        self.assertEqual(self.opener.wake(self.profile(), "inbox"), "waking")


class SourceTests(WakeCase):
    """One test per input source: asleep-and-on is opened and delivered once; off is not opened; a failed open leaves it waiting."""

    def test_telegram_opens_an_asleep_agent_and_the_retry_delivers_once(self):
        self.owner_row()
        first = self.arbiter.submit(self.request(TYPE_TELEGRAM))
        self.assertEqual((first.state, first.reason), (RESULT_DEFERRED, SESSION_STARTING))
        self.assertEqual(self.managed.opened, [AGENT])
        self.assertEqual(self.delivered, [], "nothing was delivered by the attempt that opened the session")
        again = self.arbiter.submit(self.request(TYPE_TELEGRAM))
        self.assertEqual((again.state, again.reason), ("submitted", "accepted_by_host"))
        self.assertEqual(self.delivered, ["hello"])
        self.arbiter.submit(self.request(TYPE_TELEGRAM))
        self.assertEqual(self.delivered, ["hello"], "the same key never delivers twice")

    def test_telegram_from_the_owner_turns_an_off_agent_on_first(self):
        self.owner_row("stopped")
        self.arbiter.submit(self.request(TYPE_TELEGRAM))
        self.assertEqual(self.desired(), "running")
        self.assertEqual(self.managed.opened, [AGENT])

    def test_a_failed_open_leaves_telegram_deferred_with_the_reason_and_nothing_stored(self):
        self.owner_row()
        from qorqut.managed_runtime.manager import ManagedError
        self.managed.open_error = ManagedError("resume_failed", "cannot resume")
        result = self.arbiter.submit(self.request(TYPE_TELEGRAM))
        self.assertEqual((result.state, result.reason), (RESULT_DEFERRED, "session_starting"))  # started in the background
        result = self.arbiter.submit(self.request(TYPE_TELEGRAM))
        self.assertEqual((result.state, result.reason), (RESULT_DEFERRED, "resume_failed"))
        self.assertEqual((self.delivered, self.inputs()), ([], 0))

    def test_a_direct_message_waits_for_the_open_and_is_delivered_once(self):
        for kind, key in ((TYPE_DIRECT, "k-direct-00000001"),):
            with self.subTest(kind=kind):
                self.owner_row()
                self.opener._cool.clear()
                self.delivered.clear()
                result = self.arbiter.submit(self.request(kind, key, f"text for {kind}"))
                self.assertEqual(result.state, "submitted")
                self.assertEqual(self.delivered, [f"text for {kind}"])

    def test_a_failed_open_is_not_a_delivery_for_a_direct_message(self):
        self.owner_row()
        from qorqut.managed_runtime.manager import ManagedError
        self.managed.open_error = ManagedError("driver_unavailable", "no")
        result = self.arbiter.submit(self.request(TYPE_DIRECT, "k-direct-00000002"))
        self.assertEqual((result.state, result.reason), (RESULT_DEFERRED, "driver_unavailable"))
        self.assertEqual((self.delivered, self.inputs()), ([], 0))

    def test_the_nudge_type_is_never_woken_by_the_arbiter(self):
        self.owner_row()
        result = self.arbiter.submit(self.request(TYPE_NUDGE, "k-nudge-000000001"))
        self.assertEqual((result.state, result.reason), (RESULT_DEFERRED, "session_closed"))
        self.assertEqual(self.managed.opened, [])

    def test_a_pinned_chat_send_for_an_asleep_agent_opens_it_instead_of_refusing_the_stale_pin(self):
        self.owner_row()
        result = self.chat.send(OWNER, AGENT, "hi", "key-stale-0000001", "a-binding-that-ended")
        self.assertEqual(self.managed.opened, [AGENT])
        self.assertEqual(result["binding"]["transport"], "managed")

    def test_a_chat_send_that_cannot_open_is_refused_and_stores_nothing(self):
        self.owner_row()
        from qorqut.managed_runtime.manager import ManagedError
        self.managed.open_error = ManagedError("cli_unavailable", "no")
        with self.assertRaises(DomainError) as refused:
            self.chat.send(OWNER, AGENT, "hi", "key-fail-00000001")
        self.assertEqual((refused.exception.code, self.inputs()), ("cli_unavailable", 0))

    def stage_opening(self):
        workspace = Path(self.profile()["workspace"])
        (workspace / ".qorqut").mkdir(parents=True)
        compaction_opening.stage(workspace, "handoff", "previous-conversation", "Open the new conversation")
        self.db.connection.execute(
            "INSERT INTO compactions(id,agent_id,reason,requested_at,request_json,listed_from,listed_until) "
            "VALUES('handoff',?,'owner','now',?,'now','now')",
            (AGENT, json.dumps({"session_id": "previous-conversation"})))
        self.db.connection.commit()
        return workspace

    def accept_opening(self, workspace):
        marker = compaction_opening.staged(workspace, "handoff")
        self.assertTrue(compaction_opening.release(workspace, marker, CONVERSATION))
        compaction_opening.publish(workspace, "handoff", CONVERSATION)
        self.db.connection.execute("UPDATE compactions SET opened_at='opened',opened_json=? WHERE id='handoff'",
                                   (json.dumps({"closed": "previous-conversation", "session": CONVERSATION}),))
        self.db.connection.commit()

    def test_bound_chat_input_and_nudge_wait_for_the_handoff_then_deliver(self):
        pin = self.open()
        self.assertTrue(self.arbiter.dispatch(AGENT))
        self.delivered.clear()
        workspace = self.stage_opening()
        text = "Keep this owner message for the new conversation."
        result = self.chat.send(OWNER, AGENT, text, "key-after-opening", pin)
        self.assertEqual((result["held"], result["input"]["state"]), (True, "held"))
        self.assertFalse(self.arbiter.dispatch(AGENT))
        nudge = self.request(TYPE_NUDGE, "nudge-after-opening")
        before = self.arbiter.submit(nudge)
        self.assertEqual((before.state, before.reason, before.input_id), (RESULT_DEFERRED, SESSION_STARTING, None))
        self.assertEqual(self.delivered, [])

        self.accept_opening(workspace)
        self.chat.release_held(self.profile())
        self.assertTrue(self.arbiter.dispatch(AGENT))
        self.assertFalse(self.arbiter.dispatch(AGENT))
        self.assertEqual(self.delivered, [text])
        self.assertEqual(self.arbiter.submit(nudge).state, "submitted")
        self.assertEqual(self.delivered.count(text), 1)

    def test_pinless_chat_retry_rearms_a_handoff_without_sending_its_text_first(self):
        self.owner_row()
        workspace = self.stage_opening()
        compaction_opening.pause(workspace, "handoff")
        text = "Send this after compaction."
        key = "key-pinless-after-opening"
        held = self.chat.send(OWNER, AGENT, text, key)
        self.assertEqual((held["held"], held["input"]["state"], held["created"]), (True, "held", True))
        self.assertFalse(compaction_opening.staged(workspace, "handoff")["paused"])
        self.assertEqual((self.inputs(), self.managed.opened, self.delivered), (0, [], []))

        self.bring_up()
        self.accept_opening(workspace)
        self.registry.reconcile(self.profile(), self.probe.observe(self.profile()))
        self.chat.release_held(self.profile())
        result = self.chat.send(OWNER, AGENT, text, key)
        self.assertEqual(result["input"]["state"], "waiting")
        self.assertTrue(self.arbiter.dispatch(AGENT))
        self.assertEqual(self.delivered, [text])

    def test_only_explicit_new_chat_clears_an_uncertain_opening(self):
        self.owner_row()
        workspace = self.stage_opening()
        marker = compaction_opening.staged(workspace, "handoff")
        self.assertTrue(compaction_opening.release(workspace, marker, CONVERSATION))
        compaction_opening.pause(workspace, "handoff")
        held = self.chat.send(OWNER, AGENT, "Try again", "key-uncertain-retry")
        self.assertEqual((held["held"], held["input"]["state"]), (True, "held"))
        self.assertTrue(compaction_opening.staged(workspace, "handoff")["paused"])
        self.assertEqual((self.inputs(), self.managed.opened), (0, []))

        result = self.chat.send(OWNER, AGENT, "Start a new conversation", "key-uncertain-new", new_conversation=True)
        self.assertIsNone(compaction_opening.staged(workspace, "handoff"))
        self.assertEqual(result["input"]["state"], "waiting")
        self.assertEqual(self.db.count("native_held_inputs"), 1)

    def test_new_chat_clears_a_paused_opening_that_was_never_received(self):
        self.owner_row()
        workspace = self.stage_opening()
        compaction_opening.pause(workspace, "handoff")
        self.assertIsNone(compaction_opening.staged(workspace, "handoff").get("received"))

        result = self.chat.send(OWNER, AGENT, "Start a new conversation", "key-never-received-new", new_conversation=True)
        self.assertIsNone(compaction_opening.staged(workspace, "handoff"))
        self.assertFalse(compaction_opening.waiting(workspace, None))
        self.assertEqual(self.managed.opened, [AGENT])
        self.assertEqual(self.managed.open_options[-1]["new_conversation"], True)
        self.assertEqual(result["input"]["state"], "waiting")

    def test_an_ordinary_retry_still_rearms_a_paused_opening_that_was_never_received(self):
        self.owner_row()
        workspace = self.stage_opening()
        compaction_opening.pause(workspace, "handoff")
        held = self.chat.send(OWNER, AGENT, "Try again", "key-never-received-retry")
        self.assertEqual((held["held"], held["input"]["state"]), (True, "held"))
        marker = compaction_opening.staged(workspace, "handoff")
        self.assertFalse(marker["paused"])
        self.assertEqual((self.inputs(), self.managed.opened), (0, []))

    def test_new_chat_does_not_clear_an_opening_that_is_not_paused(self):
        self.owner_row()
        workspace = self.stage_opening()
        with self.assertRaises(DomainError) as refused:
            self.chat.send(OWNER, AGENT, "Start a new conversation", "key-pending-new", new_conversation=True)
        self.assertEqual((refused.exception.code, refused.exception.retryable), ("binding_not_ready", True))
        marker = compaction_opening.staged(workspace, "handoff")
        self.assertFalse(marker.get("paused"))
        self.assertTrue(compaction_opening.waiting(workspace, None))
        self.assertEqual((self.inputs(), self.managed.opened), (0, []))

    def test_the_inbox_nudge_wakes_an_asleep_agent_and_not_an_off_one(self):
        backend = nudges.NudgeBackend(self.runtime, SimpleNamespace(), self.probe, self.registry, self.arbiter, self.locks,
                                      opener=self.opener)
        self.owner_row()
        self.assertTrue(backend._wake_agent(self.profile()))
        self.assertEqual(self.managed.opened, [AGENT])
        self.owner_row("stopped")
        self.opener._cool.clear()
        self.managed.opened.clear()
        self.assertFalse(backend._wake_agent(self.profile()))
        self.assertEqual(self.managed.opened, [])

    def test_a_notice_held_during_a_handover_reaches_the_fresh_conversation(self):
        for statement in nudge_schema.SCHEMA:
            self.db.connection.execute(statement)
        self.db.connection.execute("INSERT INTO agent_profiles VALUES(?,'{}')", (AGENT,))
        self.db.connection.execute("INSERT INTO inbox_events(id) VALUES(7)")
        self.db.connection.execute("INSERT INTO inbox_deliveries VALUES(?,7,NULL)", (AGENT,))
        instructions = SimpleNamespace(render=lambda name, **_: "You have new inbox events." if name == "inbox-nudge" else name)
        self.runtime.resolver = SimpleNamespace(
            require_agentic_view=lambda: SimpleNamespace(runtime_instructions=lambda: instructions))
        engine = InboxNudges(self.db, SimpleNamespace(authorized=lambda uow, agent_id, rows: {row["id"] for row in rows},
                                                      given=lambda *_: set(), urgent=lambda *_: set()))
        backend = nudges.NudgeBackend(self.runtime, engine, self.probe, self.registry, self.arbiter, self.locks, opener=self.opener)
        self.owner_row()
        self.assertEqual(self.opener.wake(self.profile(), "inbox", wait=True), "live")
        held = {AGENT}
        self.runtime.compaction = SimpleNamespace(holds_notices=lambda agent_id: agent_id in held, replacing=lambda agent_id: False)
        self.assertEqual(backend.step(self.profile()), "deferred")
        self.assertEqual(self.delivered, [])
        self.client.kill()                       # the conversation is closed, and another one opens
        self.client = Sleeper(self)
        with mock.patch("test_managed_chat_send.CONVERSATION", "99999999-0000-4000-8000-000000000009"):
            self.bring_up()
            held.clear()
            self.assertEqual(backend.step(self.profile()), "submitted")
            self.assertEqual([text.count("You have new inbox events.") for text in self.delivered], [1])
            self.assertNotIn(backend.step(self.profile()), ("submitted", "deferred"))
        self.assertEqual(len(self.delivered), 1)

    def test_the_inbox_status_calls_an_asleep_agent_asleep_and_an_off_one_offline(self):
        engine = SimpleNamespace(status=lambda agent_id, binding=None: {"state": "pending", "reason": "offline"})
        backend = nudges.NudgeBackend(self.runtime, engine, self.probe, self.registry, self.arbiter, self.locks, opener=self.opener)
        self.owner_row()
        self.assertEqual(backend.status(AGENT)["reason"], "asleep")
        self.owner_row("stopped")
        self.assertEqual(backend.status(AGENT)["reason"], "offline")

    def test_a_reminder_that_is_due_wakes_an_asleep_agent_and_claims_nothing(self):
        from qorqut.agents.attention_delivery import AttentionRuntime as AttentionDelivery
        delivery = AttentionDelivery.__new__(AttentionDelivery)
        self.owner_row()
        delivery._wake(self.chat, self.profile())
        self.assertEqual(self.managed.opened, [AGENT])
        self.owner_row("stopped")
        self.opener._cool.clear()
        self.managed.opened.clear()
        delivery._wake(self.chat, self.profile())
        self.assertEqual(self.managed.opened, [])


class NextProcessTests(WakeCase):
    """An owner Chat message that still waits when the agent's process stops goes to its next process."""

    def stop_process(self):
        """The client dies; the next open brings up another one."""
        self.client.kill()
        self.marker, self.managed.running = None, False
        self.client = Sleeper(self)

    def deliver(self):
        while self.chat.arbiter.dispatch(AGENT):
            pass

    def states(self):
        return [tuple(row) for row in self.db.connection.execute("SELECT state,reason FROM native_inputs ORDER BY sequence")]

    def test_it_opens_the_next_process_and_is_delivered_once_in_its_order(self):
        pin = self.open()
        self.deliver()
        for number in ("one", "two"):
            self.chat.send(OWNER, AGENT, number, "key-wait-" + number, pin)
        self.stop_process()
        self.managed.first.clear()
        self.deliver()                          # sees the stop: the messages open the next process with the plain notice
        self.assertEqual(self.states()[1:], [("waiting", None)] * 2)
        self.assertEqual([text for _, text, _ in self.managed.first if not text.startswith(WAKE_TEXT)], [])
        self.assertEqual(self.managed.opened, [AGENT])
        self.runtime.compaction_handoff.continued = lambda *_: None
        with mock.patch.object(self.chat, "_entries", return_value=([], None, None, 0)):
            shown = {item["body"]: item for item in self.chat.state(OWNER, AGENT)["inputs"]}
        live = store.live_session(self.db.connection, AGENT)["id"]
        self.assertNotEqual(live, pin)
        self.assertEqual([(shown[text]["state"], shown[text]["binding"]["binding_id"]) for text in ("one", "two")],
                         [("waiting", live)] * 2)
        self.deliver()
        self.assertEqual(self.delivered, ["open it", "one", "two"])
        self.deliver()
        self.assertEqual(len(self.delivered), 3)
        self.assertEqual([state for state, _ in self.states()], ["submitted"] * 3)

    def test_for_an_agent_the_owner_turned_off_it_waits_and_goes_before_the_message_that_turns_it_on(self):
        pin = self.open()
        self.deliver()
        self.chat.send(OWNER, AGENT, "one", "key-wait-one", pin)
        self.opener.turn_off(AGENT)
        self.stop_process()
        self.managed.first.clear()
        self.deliver()
        self.assertEqual((self.managed.opened, self.states()[1]), ([], ("waiting", None)))
        self.chat.send(OWNER, AGENT, "two", "key-wait-two")
        self.assertNotIn("two", [text for _, text, _ in self.managed.first])
        self.deliver()
        self.assertEqual(self.delivered, ["open it", "one", "two"])

    def test_what_the_old_process_may_have_or_was_alone_meant_for_is_not_given_to_the_next_one(self):
        self.managed.staged_uuid = lambda agent_id, text: "u" if text == "open it" else None
        pin = self.open()                       # its text went to the process as its first message
        self.chat.send(OWNER, AGENT, "/exit", "key-wait-exit", pin)
        self.chat.arbiter.submit(InputRequest(AGENT, TYPE_NUDGE, "nudge:1", "an update note", wait=True))
        self.stop_process()
        self.deliver()
        self.deliver()
        self.assertEqual(self.states(), [("uncertain", "session_ended_during_submit"), ("undelivered", "session_ended"),
                                         ("undelivered", "session_ended")])
        self.assertEqual((self.delivered, self.managed.opened), ([], []))


class ReaderTests(WakeCase):
    def test_availability_names_open_asleep_off_and_unavailable(self):
        a = liveness.availability
        self.assertEqual(a(open_session=True, desired_state="running", can_open=True), "open")
        self.assertEqual(a(open_session=False, desired_state=None, can_open=True), "asleep")
        self.assertEqual(a(open_session=False, desired_state="running", can_open=True), "asleep")
        self.assertEqual(a(open_session=False, desired_state="stopped", can_open=True), "off")
        self.assertEqual(a(open_session=False, desired_state="paused", can_open=True), "unavailable")
        self.assertEqual(a(open_session=False, desired_state="running", can_open=False), "unavailable")

    def test_the_chat_view_of_a_closed_agent_says_whether_it_is_off(self):
        self.owner_row()
        self.assertFalse(self.chat.session_view(self.profile(), None)["managed"]["off"])
        self.owner_row("stopped")
        self.assertTrue(self.chat.session_view(self.profile(), None)["managed"]["off"])

    def test_the_activity_list_reports_an_asleep_agent_as_asleep_and_an_off_one_as_off(self):
        tracker = activity_module.AgentActivity.__new__(activity_module.AgentActivity)
        tracker.runtime = SimpleNamespace(native_chat=self.chat)
        self.owner_row()
        owner = {"desired_state": "running"}
        self.assertEqual(tracker.availability("offline", owner), "asleep")
        self.assertEqual(tracker.availability("offline", {"desired_state": "stopped"}), "off")
        self.assertEqual(tracker.availability("running", owner), "open")
        tracker.runtime = SimpleNamespace()
        self.assertIsNone(tracker.availability("offline", owner))


class FailureStreakTests(unittest.TestCase):
    def test_a_streak_counts_failures_and_ends_at_the_first_success(self):
        now = [100.0]
        failures = OpenFailures(clock=lambda: __import__("datetime").datetime.fromtimestamp(now[0], __import__("datetime").timezone.utc))
        self.assertIsNone(failures.streak("a"))
        failures.failed("a", "cli_unavailable")
        now[0] = 200.0
        failures.failed("a", "cli_unavailable")
        code, since, count = failures.streak("a")
        self.assertEqual((code, count), ("cli_unavailable", 2))
        failures.opened("a")
        self.assertIsNone(failures.streak("a"))

    def test_only_the_repeating_reasons_make_a_streak(self):
        failures = OpenFailures()
        for code in ("open_busy", "open_timeout", "session_opening"):
            failures.failed("a", code)
            failures.failed("a", code)
        self.assertIsNone(failures.streak("a"))


if __name__ == "__main__":
    unittest.main()
