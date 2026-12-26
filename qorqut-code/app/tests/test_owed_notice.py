"""The notice of what Ordubashy still owes when a turn ends. Synthetic data only."""
from types import SimpleNamespace as NS
import json
import time
import unittest

from qorqut.inbox.owed_notice import OwedNotice
from qorqut_operations.contracts import new_id, utc_now
from qorqut_operations.inbox.event_ids import names as event_names

import test_inbox_resolve_messages as messages


class OwedNoticeTests(unittest.TestCase):
    (agent, coordinator, ok, work, reply, count, refused, sql, one, call, resolve, turn, intake, state, post, posted, respond,
     inbox_result, item, event_id, submit, read_submission) = (getattr(messages.OwnerMessageTests, name) for name in (
        'agent', 'coordinator', 'ok', 'work', 'reply', 'count', 'refused', 'sql', 'one', 'call', 'resolve', 'turn', 'intake',
        'state', 'post', 'posted', 'respond', 'inbox_result', 'item', 'event_id', 'submit', 'read_submission'))

    def setUp(self):
        messages.OwnerMessageTests.setUp(self)
        self.inbox.resolver = NS(runtime_context=lambda principal: self.worker)
        self.sent = []
        self.sql('INSERT INTO native_sessions(id,agent_id,provider,conversation_id,generation,transport,process_pid,process_started,'
                 "observed_at,verified_at) VALUES('s',?,'claude','one',1,'managed',1,'x',?,?)", self.worker.principal_id,
                 utc_now(), utc_now())
        self.notice = OwedNotice(NS(database=self.db, inbox=self.inbox, native_chat=NS(arbiter=self)))

    def admit_nudge(self, agent, source_key, text, *, expected_binding, metadata):
        """The arbiter: it keeps the input as the real one does."""
        self.sql('INSERT INTO native_inputs(id,agent_id,session_id,origin,input_type,source_key,request_hash,metadata_json,state,'
                 "sequence,created_at,updated_at) VALUES(?,?,'s','system','inbox_nudge',?,?,?,'submitted',?,?,?)", new_id(), agent,
                 source_key, '0' * 64, json.dumps(metadata), len(self.sent) + 1, utc_now(), utc_now())
        self.sent.append(text)

    def show(self, event):
        """``inbox_list`` or a notice showed the event to the conversation."""
        with self.db.transaction() as uow:
            public = event_names(uow, [event])[event]
            uow.connection.execute('INSERT INTO inbox_conversation_deliveries(agent_id,conversation_id,event_id,source_version,state,'
                                   "delivered_at) VALUES(?,'one',?,1,'open',?)", (self.worker.principal_id, public, utc_now()))
        return str(public)

    def end(self, at=None):
        self.notice.turn_ended({'agent_id': self.worker.principal_id, 'id': 's', 'provider': 'claude', 'conversation_id': 'one'},
                               at or utc_now())
        return len(self.sent)

    def named(self):
        return json.loads(self.sent[-1].splitlines()[1])

    def card(self):
        self.intake()
        return self.one('SELECT event_id FROM signoff_submission_state WHERE submission_id=?', self.submission['id'])[0]

    def test_an_unrecorded_card_answer_is_named_once_and_nothing_when_all_is_settled(self):
        event, before = self.card(), utc_now()
        self.assertEqual(self.end(), 0)                        # not shown to this conversation yet
        time.sleep(0.005)                                      # SQLite compares these times in whole milliseconds
        public = self.show(event)
        self.assertEqual(self.end(before), 0)                  # shown only after the turn that ended
        self.assertEqual(self.end(), 1)
        self.assertEqual([str(item['event_id']) for item in self.named()['not_recorded']], [public])
        self.assertEqual(self.end(), 1)
        self.resolve([messages.NO_ASK], event_id=self.event, expected_version=self.version, complete=True)
        self.assertEqual(self.end(), 1)

    def test_a_message_typed_to_the_conversation_counts_as_shown_to_it(self):
        signoff = self.posted(self.worker)                     # a reply by Telegram: a note, typed and not listed
        with self.db.transaction() as uow:
            self.signoffs.notes.append(self.ctx, uow.repository('signoffs', project_id=None).get(signoff['id']), 'Later.', uow)
        event = self.one("SELECT id FROM inbox_events WHERE source_type='signoffs' AND actor_id=?", self.owner)[0]
        self.sql('INSERT INTO native_inputs(id,agent_id,session_id,origin,input_type,source_key,request_hash,metadata_json,state,'
                 "sequence,created_at,updated_at,settled_at) VALUES('t',?,'s','owner','telegram','t',?,?,'submitted',9,?,?,?)",
                 self.worker.principal_id, '0' * 64, json.dumps({'inbox_event': event}), '2000-01-01T00:00:00Z', utc_now(),
                 '2000-01-02T00:00:00Z')
        self.assertEqual(self.end('2000-01-01T12:00:00Z'), 0)  # typed only after the turn that ended
        self.assertEqual(self.end(), 1)
        public = self.show(event)                              # listed later: the same row, not named again
        self.assertEqual([str(item['event_id']) for item in self.named()['not_recorded']], [public])
        self.assertEqual(self.end(), 1)

    def test_an_untold_result_is_named_once(self):
        source = self.turn(self.worker.principal_id)
        self.resolve([self.work('blocker', 'Order them')], source=source, complete=True)
        self.assertEqual(self.end(), 1)
        self.assertEqual(self.named(), {'not_told': [{'source': source, 'clause': 'c1', 'title': 'Order them'}]})
        self.assertEqual(self.end(), 1)
        self.resolve([self.work('blocker', 'Call them')], source=source)
        self.assertEqual((self.end(), [item['clause'] for item in self.named()['not_told']]), (2, ['c2']))

    def test_the_owners_next_message_and_a_paused_session_keep_it_back(self):
        self.show(self.card())
        ended = utc_now()
        self.sql('INSERT INTO native_inputs(id,agent_id,session_id,origin,input_type,source_key,request_hash,state,sequence,'
                 "created_at,updated_at) VALUES('o',?,'s','owner','chat','o',?,'waiting',9,?,?)", self.worker.principal_id,
                 '0' * 64, '2000-01-01T00:00:00Z', utc_now())
        self.assertEqual(self.end(ended), 0)
        self.sql("UPDATE native_inputs SET state='undelivered', settled_at=?", utc_now())
        self.sql("INSERT INTO native_session_owners(agent_id,consumer_id,binding_json,generation,desired_state) "
                 "VALUES(?,'c','{\"session\":\"s\"}',1,'paused')", self.worker.principal_id)
        self.assertEqual(self.end(ended), 0)
        self.sql("UPDATE native_session_owners SET desired_state='running'")
        self.assertEqual(self.end(ended), 1)

    def test_only_ordubashy_gets_it(self):
        self.show(self.card())
        self.sql("UPDATE installation SET management_coordinator_id=? WHERE id='service'", self.agent('session').principal_id)
        self.assertEqual(self.end(), 0)


if __name__ == '__main__':
    unittest.main()
