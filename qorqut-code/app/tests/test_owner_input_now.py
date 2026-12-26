"""What the owner says elsewhere reaches Ordubashy at the next safe step, and once: a card answer that changes his work does
not wait out the spacing between two notices, and an inbox notice does not repeat what a source typed to him itself."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from qorqut.native_chat import direct_inputs, nudges, store
from qorqut.native_chat.contracts import InputRequest, STATE_SUBMITTED, STATE_SUBMITTING, TYPE_TELEGRAM
from qorqut.native_chat.nudges import HostVisibility, NudgeBackend, binding_of
from qorqut_operations.contracts import new_id
from qorqut_operations.inbox_nudges import Binding, InboxNudges, Reservation, Waiting

import test_inbox_notice_rows as rows
from test_managed_chat_send import AGENT
import test_managed_wake as wake
import test_unread_notice as unread
from test_timeline_delivery import FIRST


class UrgentAnswerTests(rows.InboxNoticeRowsTests):
    def setUp(self):
        super().setUp()
        with self.db.transaction() as uow:      # the worker of these fixtures is the configured Ordubashy
            uow.connection.execute("UPDATE installation SET management_coordinator_id=?", (self.worker.principal_id,))
        self.ahead = 0
        self.engine = self.backend.engine = InboxNudges(self.db, HostVisibility(self.inbox), clock=self.clock)

    def clock(self):
        return datetime.now(timezone.utc) + timedelta(seconds=self.ahead)

    def due(self):
        """The reservation a pass would make now, or why it waits."""
        binding = Binding('binding', self.worker.principal_id, 'claude', FIRST, 1, 'managed', 1, 'started')
        verdict = self.engine.prepare(self.worker.principal_id, binding)
        if isinstance(verdict, Waiting):
            return verdict.reason
        self.backend._send({'id': binding.binding_id}, verdict)
        return verdict

    def approve(self, key, feedback=None):
        signoff = self.posted(self.worker, key=key, form={'title': key})
        with self.db.transaction() as uow:
            row = uow.repository('signoffs', project_id=None).get(signoff['id'])
            self.signoffs.submissions.capture(self.ctx, row, {'decision': 'approve', 'feedback': feedback},
                {'kind': 'approve', 'by': self.owner, 'at': '2026-01-01T00:00:00Z', 'message_id': None}, uow, kind='decision')

    def test_a_burst_of_answers_comes_in_one_notice_without_waiting_for_the_minute(self):
        self.answered('one')
        self.assertEqual(self.due(), 'gathering')
        self.ahead = 6
        self.assertIsInstance(self.due(), Reservation)
        self.ahead = 0
        self.answered('two')
        self.answered('three')
        self.assertEqual(self.due(), 'gathering')             # not the minute since the notice just typed
        self.ahead = 7
        self.assertEqual(len(self.due().event_ids), 2)

    def test_a_plain_approval_keeps_the_pace_and_one_with_words_does_not(self):
        self.answered('one')
        self.ahead = 6
        self.assertIsInstance(self.due(), Reservation)
        self.approve('plain')
        self.assertEqual(self.due(), 'minimum_spacing')
        self.approve('worded', feedback='Send it on Monday.')
        self.ahead = 12
        self.assertEqual(len(self.due().event_ids), 2)        # the plain one waiting goes along

    def test_a_note_on_a_card_is_urgent_only_for_ordubashy(self):
        signoff = self.posted(self.worker, key='noted', form={'title': 'noted'})
        with self.db.transaction() as uow:
            row = uow.repository('signoffs', project_id=None).get(signoff['id'])
            self.signoffs.notes.append(self.ctx, row, 'Not this week.', uow)
        with self.db.read() as uow:
            events = uow.connection.execute("SELECT * FROM inbox_events WHERE source_type='signoffs' AND actor_id=?",
                                            (self.owner,)).fetchall()
            port = HostVisibility(self.inbox)
            self.assertEqual(port.urgent(uow, self.worker.principal_id, events), {row['id'] for row in events})
            self.assertTrue(events)
            self.assertEqual(port.urgent(uow, 'another-agent', events), set())


class DirectInputTests(unread.UnreadNoticeTests):
    """A message a source typed to him (Telegram) stands for its inbox event in that conversation."""

    def setUp(self):
        super().setUp()
        port = HostVisibility(None)
        self.engine = InboxNudges(self.database, NS(authorized=lambda uow, agent_id, events: {row["id"] for row in events},
                                                    given=port.given, urgent=lambda *_: set()), clock=self.clock)

    def typed(self, session, event_id, words):
        self.conn.execute("INSERT INTO inbox_events VALUES(?)", (event_id,))
        self.conn.execute("INSERT INTO inbox_deliveries VALUES(?,?,NULL)", (unread.AGENT, event_id))
        request = InputRequest(unread.AGENT, TYPE_TELEGRAM, f"telegram:{event_id}", words, steer=True,
                               metadata={"inbox_event": event_id})
        row = store.insert_input(self.conn, session, request, store.request_hash(request), state=STATE_SUBMITTING)
        store.settle_input(self.conn, row["id"], STATE_SUBMITTED, "queued_mid_turn", {}, (STATE_SUBMITTING,))

    def test_it_is_not_told_again_there_and_is_told_to_another_conversation(self):
        session = self.bind(1)
        self.typed(session, 7, "The words.")
        self.assertEqual(self.engine.prepare(unread.AGENT, binding_of(session)).reason, "coalesced")
        self.assertEqual(self.engine.status(unread.AGENT, binding=binding_of(session))["state"], "submitted")
        other = {**session, "conversation_id": "the-next-one"}
        self.assertEqual(self.engine.prepare(unread.AGENT, binding_of(other)).event_ids, (7,))

    def test_one_still_queued_when_the_process_stopped_is_told_again(self):
        first = self.bind(1)
        self.typed(first, 7, "Read this.")
        self.typed(first, 8, "Lost with the process.")
        attachment = {"type": "queued_command", "prompt": "Read this.", "commandMode": "prompt", "origin": {"kind": "human"}}
        self.end(first, [{"type": "attachment", "sessionId": "session", "uuid": "a", "attachment": attachment}])
        again = self.engine.prepare(unread.AGENT, binding_of(self.bind(2)))
        self.assertEqual(again.event_ids, (8,))


class OwnerFirstTests(wake.WakeCase):
    def test_no_notice_while_a_source_still_has_the_owners_message_to_type(self):
        self.db.connection.execute("INSERT INTO agent_profiles VALUES(?,'{}')", (AGENT,))
        self.owner_row()
        self.assertEqual(self.opener.wake(self.profile(), "inbox", wait=True), "live")
        source = NS(waiting=True)
        source.queued = lambda uow, agent_id, since: source.waiting
        self.runtime.selection = NS(owner_input_sources={"telegram": source})
        engine = NS(prepare=lambda *args, **kwargs: Waiting("idle"))
        backend = NudgeBackend(self.runtime, engine, self.probe, self.registry, self.arbiter, self.locks, opener=self.opener)
        self.assertEqual(backend.step(self.profile()), "owner_input_first")
        source.waiting = False
        self.assertEqual(backend.step(self.profile()), "idle")


# The inherited cases run where they are defined.
for case, parent in ((UrgentAnswerTests, rows.InboxNoticeRowsTests), (DirectInputTests, unread.UnreadNoticeTests)):
    for name in dir(parent):
        if name.startswith('test_'):
            setattr(case, name, None)


if __name__ == "__main__":
    unittest.main()
