"""The intake read of ``inbox_list``: public event IDs, older unfinished work, and reads that change nothing."""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import PropertyMock, patch

from qorqut.inbox.service import HostInbox
from qorqut.intake_contracts import FullInboxDetail, InboxDetail, InboxListRow
from qorqut.transport import batches, mcp, mcp_outcomes, mcp_presentation
from qorqut.transport.mcp import bounded_result
from qorqut.domains.timeline_delivery import TimelineDelivery
from qorqut_operations.contracts import Principal
from test_timeline_delivery import Caller, Headers, FIRST
from qorqut.transport.mcp_presentation import present
from qorqut_operations.contracts import new_id, plain
from qorqut_operations.records import public_ids

import test_inbox_signoff_notes as notes
from qorqut_operations.inbox.intake_ledger import IntakeLedger

PAST, FUTURE = '2000-01-01T00:00:00Z', '2999-01-01T00:00:00Z'


class InboxIntakeReadTests(unittest.TestCase):
    agent = notes.SignoffInboxNotesTests.agent
    coordinator = notes.SignoffInboxNotesTests.coordinator
    post = notes.SignoffInboxNotesTests.post
    posted = notes.SignoffInboxNotesTests.posted
    respond = notes.SignoffInboxNotesTests.respond
    setUp = notes.SignoffInboxNotesTests.setUp

    def answered(self, key):
        """A Signoff the owner answered with a note, which leaves one pending submission event."""
        signoff = self.posted(self.worker, key=key, form={'title': key})
        result = self.respond(signoff, notes='Owner words.')
        self.assertEqual(result.status, 'ok', result.error)
        return signoff

    def listed(self, **arguments):
        result = self.app.invoke(self.worker, 'inbox_list', {'scope': 'global', **arguments})
        self.assertEqual(result.status, 'ok', result.error)
        return plain(result.data)

    def internal(self, public):
        with self.db.read() as uow:
            kind, target = public_ids.resolve(uow.connection, public)
        self.assertEqual(kind, 'inbox_event')
        return int(target)

    def set_state(self, event, **values):
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE signoff_submission_state SET ' + ','.join(f'{key}=?' for key in values) +
                                   ' WHERE event_id=?', (*values.values(), event))

    def states(self):
        with self.db.read() as uow:
            return [dict(row) for row in uow.connection.execute('SELECT * FROM signoff_submission_state ORDER BY event_id')]

    def acknowledge(self, *events, **arguments):
        return self.app.invoke(self.worker, 'inbox_acknowledge', {'scope': 'global', 'event_ids': list(events), **arguments},
                               {'idempotency_key': new_id()})

    def test_conversation_receives_unchanged_entries_as_short_lines(self):
        long_note = 'Owner words beyond eighty characters: ' + 'detail-' * 12
        signoff = self.posted(self.worker, key='one', form={'title': 'one'})
        self.assertEqual(self.respond(signoff, notes=long_note).status, 'ok')
        delivery = TimelineDelivery(NS(database=self.db))
        headers = Headers(**{'x-qorqut-native-session': FIRST})
        transport = mcp.MCPTransport(NS(application=self.app, registry=self.registry, database=self.db), None, None,
                                     caller=Caller(self.worker))
        actor = NS(principal=Principal(self.worker.principal_id, 'agent'))
        request = NS(request=NS(headers=headers, scope={}), meta={})

        async def authorize():
            return actor

        def deliveries():
            with self.db.read() as uow:
                return [dict(row) for row in uow.connection.execute('SELECT * FROM inbox_conversation_deliveries')]

        def read(**args):
            return asyncio.run(transport._single_result('inbox_list', {'scope': 'global', **args}, actor))['data']
        with patch.object(type(transport.server), 'request_context', new_callable=PropertyMock, return_value=request):
            self.assertEqual(deliveries(), [])
            batch_args = {'result_detail': 'receipts', 'operations': [
                {'id': 'inbox', 'operation': 'inbox_list', 'arguments': {'scope': 'global'}}]}
            batches.validate_entries(batch_args, self.registry)
            batch_wire = asyncio.run(batches.execute(batch_args, invoke=transport._single_result, authorize=authorize,
                                                     registry=self.registry))
            receipt = mcp_outcomes.batch_receipts(mcp_outcomes.batch_index(mcp_presentation.finalize(batch_wire), receipts=True))
            self.assertNotIn('detail-', json.dumps(receipt))
            self.assertNotIn(long_note[:80], json.dumps(receipt))
            self.assertEqual(deliveries(), [])

            first = read()['items'][0]
            self.assertIn('entries', first)
            self.assertIn(long_note, first['entries'][0]['text'])
            second = read()['items'][0]
            self.assertEqual(second['id'], first['id'])
            self.assertIn('unchanged_since', second)
            self.assertEqual(second['owner_note'], long_note[:80])
            self.assertNotIn('entries', second)
            self.assertIn('input', read(event_id=first['id']))
            with self.db.transaction() as uow:
                uow.connection.execute('UPDATE inbox_conversation_deliveries SET source_version=source_version-1 WHERE event_id=?',
                                       (first['id'],))
            self.assertIn('entries', read()['items'][0])
            self.assertIn('unchanged_since', read()['items'][0])
            self.set_state(self.internal(first['id']), status='blocked')
            self.assertIn('entries', read()['items'][0])
            self.assertIn('unchanged_since', read()['items'][0])
            delivery.start(self.worker.principal_id, FIRST, 'compact', None)
            self.assertIn('entries', read()['items'][0])
            headers.values = {}
            self.assertIn('entries', read()['items'][0])
            self.assertIn('entries', read()['items'][0])

    def test_a_row_is_named_by_one_stable_public_id_and_a_read_claims_nothing(self):
        self.answered('one')
        before = self.states()
        first, second = self.listed()['items'], self.listed()['items']
        self.assertEqual([row['id'] for row in first], [row['id'] for row in second])
        self.assertTrue(all(public_ids.is_public(row['id']) for row in first))
        self.assertTrue(all(len(row['summary']) <= 200 for row in first))
        self.assertEqual(self.states(), before)

    def test_older_unfinished_work_is_listed_once_beyond_the_cursor_and_paging_ends(self):
        for key in ('pending', 'expired', 'blocked', 'live', 'done', 'newer'):
            self.answered(key)
        rows = self.listed(limit=100)['items']
        by_key = {row['summary']: (row['id'], self.internal(row['id'])) for row in rows}
        self.set_state(by_key['expired'][1], status='processing', lease_until=PAST, generation=1)
        self.set_state(by_key['blocked'][1], status='blocked')
        self.set_state(by_key['live'][1], status='processing', lease_until=FUTURE, generation=1)
        self.set_state(by_key['done'][1], status='handled')
        page = self.listed(after=by_key['done'][1], limit=100)
        self.assertEqual([row['id'] for row in page['items']],
                         [by_key[key][0] for key in ('pending', 'expired', 'blocked', 'newer')])
        self.assertIsNone(page['next_cursor'])
        first = self.listed(limit=2)
        self.assertEqual(first['next_cursor'], by_key['expired'][1])
        self.assertIsInstance(first['next_cursor'], int)

    def test_an_acknowledged_delivery_with_a_pending_submission_is_listed(self):
        self.answered('one')
        row = self.listed()['items'][0]
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE inbox_deliveries SET acknowledged_at=? WHERE agent_id=? AND event_id=?',
                                   (PAST, self.worker.principal_id, self.internal(row['id'])))
        self.assertIn(row['id'], [item['id'] for item in self.listed()['items']])

    def test_acknowledge_takes_the_public_id_and_the_integer(self):
        first, second = self.answered('one'), self.answered('two')
        rows = {row['summary']: row['id'] for row in self.listed()['items']}
        events = {key: self.internal(rows[key]) for key in ('one', 'two')}
        for given, event in ((rows['one'], events['one']), (rows['one'].upper(), events['one']),
                             (events['two'], events['two']), (str(events['two']), events['two'])):
            result = self.acknowledge(given, note_refs=[{'event_id': given, 'message_id': self.message(
                first if event == events['one'] else second)}])
            self.assertEqual(result.status, 'ok', result.error)
            self.assertEqual([entry['event_id'] for entry in plain(result.data)['still_pending']], [event])
        unknown = self.acknowledge('zzzzzz')
        self.assertEqual(unknown.error['code'], 'not_found', unknown.error)

    def test_a_digit_only_public_id_is_never_read_as_an_integer_argument(self):
        self.answered('one')
        row = self.listed()['items'][0]
        event = self.internal(row['id'])
        with self.db.transaction() as uow:
            public_ids.register(uow.connection, 'inbox_event', '999999', '234567')
        with self.db.read() as uow:
            self.assertEqual(notes.public_inputs.translate(uow.connection, self.registry.get('inbox_acknowledge').input_schema,
                {'event_ids': ['234567', 234567, str(event)]})['event_ids'], [999999, 234567, event])

    def claim_shape(self, event, **values):
        """Ten stored clauses and no disposition."""
        with self.db.read() as uow:
            identity = uow.connection.execute('SELECT submission_id FROM signoff_submission_state WHERE event_id=?',
                                              (event,)).fetchone()[0]
        clauses = [{'kind': ('request', 'question', 'informational')[index % 3], 'text': f'Clause {index}',
                    'id': f'{identity}:{index}', 'followup_key': f'{identity}:{index}'} for index in range(10)]
        self.set_state(event, clauses_json=json.dumps(clauses), **values)
        return identity, clauses

    def row(self, public):
        row = next(item for item in self.listed(limit=100)['items'] if item['id'] == public)
        InboxListRow.model_validate({key: row[key] for key in InboxListRow.model_fields if key in row})
        return row

    def detail(self, event_id):
        data = self.listed(event_id=event_id)
        FullInboxDetail.model_validate(data)
        compact = present('inbox_list', {'status': 'ok', 'data': data})['data']
        InboxDetail.model_validate({'asks': [], **compact})
        return data

    def one(self):
        self.answered('one')
        public = self.listed()['items'][0]['id']
        return public, self.internal(public)

    def test_status_open_for_an_expired_claim_with_ten_clauses(self):
        public, event = self.one()
        self.claim_shape(event, status='processing', lease_until=PAST, generation=1)
        row = self.row(public)
        self.assertEqual((row['kind'], row['status'], row['schema_version']), ('signoff_submission', 'open', 1))
        self.assertGreaterEqual(row['source_version'], 1)
        self.assertEqual([ask['kind'] for ask in self.detail(public)['asks'][:3]], ['track', 'answer', 'information'])

    def test_status_partial(self):
        public, event = self.one()
        identity, _ = self.claim_shape(event)
        self.set_state(event, dispositions_json=json.dumps([{'clause_id': identity + ':0', 'kind': 'no_action'}]))
        self.assertEqual(self.row(public)['status'], 'partial')
        self.assertEqual([ask['clause'] for ask in self.detail(public)['asks']], [f'c{index}' for index in range(2, 11)])

    def test_status_needs_attention_for_a_reopened_clause_and_for_three_refusals(self):
        public, event = self.one()
        identity, _ = self.claim_shape(event)
        self.set_state(event, dispositions_json=json.dumps(
            [{'clause_id': identity + ':0', 'kind': 'reopened', 'was': {'clause_id': identity + ':0', 'kind': 'answered'}}]))
        self.assertEqual(self.row(public)['status'], 'needs_attention')
        self.assertEqual(self.detail(public)['asks'][0]['kind'], 'answer')
        self.set_state(event, dispositions_json=None)
        with self.db.transaction() as uow:
            ledger = IntakeLedger(uow)
            ledger.ensure(('signoff_submission', identity), self.owner, PAST)
            for _ in range(3):
                ledger.record_refusal(('signoff_submission', identity), 'c1:track', ['task_id'])
        self.assertEqual(self.row(public)['status'], 'needs_attention')
        self.assertEqual(self.detail(public)['missing_evidence'],
                         [{'clause': 'c1', 'kind': 'track', 'fields': ['task_id']}])

    def test_status_blocked_and_handled(self):
        public, event = self.one()
        self.set_state(event, status='blocked')
        self.assertEqual(self.row(public)['status'], 'blocked')
        self.set_state(event, status='handled')
        # A handled submission stays listed until its delivery is acknowledged.
        self.assertEqual(self.row(public)['status'], 'handled')
        self.assertNotIn('next_action', self.detail(public))

    def test_an_open_request_clause_asks_to_track(self):
        public, event = self.one()
        self.claim_shape(event)
        self.assertEqual(self.detail(public)['asks'][0], {'clause': 'c1', 'kind': 'track', 'text': 'Clause 0'})

    def test_detail_gives_the_exact_long_input_and_another_agents_event_is_not_found(self):
        words = 'Exact owner words. ' * 400
        signoff = self.posted(self.worker)
        self.assertEqual(self.respond(signoff, notes=words).status, 'ok')
        public = self.listed()['items'][0]['id']
        before = self.states()
        data = self.detail(public)
        self.assertEqual(data['input']['payload']['notes'], words)
        self.assertEqual(data['next_action']['tool'], 'inbox_resolve')
        self.assertEqual(data['next_action']['arguments']['event_id'], public)
        self.assertEqual(data['next_action']['arguments']['expected_version'], data['source_version'])
        # The transport's size limit never cuts the input either.
        large = {**data, 'input': {'payload': {'notes': words * 10}}}
        shown = bounded_result(self.registry, 'inbox_list',
                               present('inbox_list', {'status': 'ok', 'data': large}), new_id())
        self.assertEqual(shown['data']['input']['payload']['notes'], words * 10)
        self.assertEqual(self.states(), before)
        other = self.agent('session')
        result = self.app.invoke(other, 'inbox_list', {'scope': 'global', 'event_id': public})
        self.assertEqual(result.error['code'], 'not_found', result.error)

    def test_a_fresh_owner_message_is_never_offered_a_call_that_closes_it(self):
        public, _ = self.one()
        data = self.detail(public)
        self.assertEqual(data['next_action'], {'tool': 'inbox_resolve',
            'arguments': {'event_id': public, 'expected_version': data['source_version']}})

    def test_a_legacy_response_without_a_note_is_a_notification_showing_the_choices(self):
        signoff = self.posted(self.worker)
        self.assertEqual(self.respond(signoff).status, 'ok')
        with self.db.transaction() as uow:
            cursor = uow.connection.execute('INSERT INTO inbox_events(source_type,source_id,actor_id,event_type,summary,'
                "visibility_json,created_at) VALUES('signoffs',?,?,'response_submitted','legacy','{}',?)",
                (signoff['id'], self.owner, PAST))
            uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)',
                                   (self.worker.principal_id, cursor.lastrowid))
        public = next(row['id'] for row in self.listed()['items'] if row['summary'] == 'legacy')
        row = self.row(public)
        self.assertEqual((row['kind'], row['status']), ('notification', 'open'))
        self.assertNotIn('source_version', row)
        data = self.detail(public)
        self.assertEqual(data['asks'], [])
        self.assertIn('decision', data['input'])
        self.assertEqual(data['next_action'], {'tool': 'inbox_resolve', 'arguments': {'event_id': public}})

    def test_the_owner_message_of_a_private_thread_without_a_peer(self):
        with self.db.transaction() as uow:
            uow.connection.execute("INSERT INTO owner_conversations(id,source_key,source_type,source_id,audience,created_at,"
                "updated_at) VALUES('c','c','task','work','owner_ordubashy',?,?)", (PAST, PAST))
            uow.connection.execute("INSERT INTO owner_conversation_messages(id,conversation_id,created_by,author_role,body,"
                "created_at) VALUES('m','c',?,'owner','Do it.',?)", (self.owner, PAST))
            message = HostInbox(NS()).owner_thread_message({'event_type': 'private_message', 'source_id': 'c',
                'actor_id': self.owner, 'created_at': PAST}, uow)
        self.assertEqual(message, {'id': 'thread:m', 'text': 'Do it.', 'record': {'type': 'task', 'id': 'work'}})

    def message(self, signoff):
        read = self.app.invoke(self.worker, 'signoffs_get', {'scope': 'global', 'signoff_id': signoff['id']})
        self.assertEqual(read.status, 'ok', read.error)
        return plain(read.data)['signoff']['decision']['message_id']

    # ----- the Tasks an input names --------------------------------------------------------------------------------

    def named(self, task, project=None):
        """A Task under an ID its public name can be drawn for, and that name."""
        with self.db.transaction() as uow:
            uow.repository('tasks', project_id=project).insert({'id': task, 'title': 'Ship the parcel', 'status': 'working',
                'created_by': self.owner, 'worker_ids_json': [self.worker.principal_id]})
            return public_ids.public_id(uow.connection, 'task', task)

    def test_the_detail_shows_the_tasks_an_input_names(self):
        name = self.named(new_id())
        signoff = self.posted(self.worker, key='asks', form={'title': 'Parcel'})
        self.assertEqual(self.respond(signoff, notes=f'Is {name} sent? And zzzzzz?').status, 'ok')
        row = self.listed()['items'][0]
        self.assertNotIn('tasks', row)
        detail = self.detail(row['id'])
        self.assertEqual((detail['tasks_total'], detail['tasks'][0]['id'], detail['tasks'][0]['status'],
                          [worker['name'] for worker in detail['tasks'][0]['workers']]), (1, name, 'working', ['ordubashy']))

    def test_a_message_shows_its_tasks_and_hides_an_unreadable_one(self):
        name, hidden = self.named(new_id()), self.named(new_id(), self.project)
        with self.db.transaction() as uow:
            identity = new_id()
            event = uow.connection.execute(
                "INSERT INTO inbox_events(source_type,source_id,actor_id,event_type,summary,visibility_json,created_at) "
                "VALUES('agent_messages',?,?,'direct_message','Example','{}','2026-11-01T00:00:00Z')", (identity, self.owner)).lastrowid
            uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (self.worker.principal_id, event))
            uow.connection.execute('INSERT INTO agent_messages(id,event_id,sender_id,recipient_id,current_sender_id,current_recipient_id,'
                'thread_id,body,created_at) VALUES(?,?,?,?,?,?,?,?,?)', (identity, event, self.owner, self.worker.principal_id, self.owner,
                self.worker.principal_id, identity, f'Check {name} and {hidden}.', '2026-11-01T00:00:00Z'))
        self.worker = replace(self.worker, allowed_project_ids=frozenset())
        detail = self.detail(event)
        self.assertEqual((detail['tasks_total'], [task['id'] for task in detail['tasks']]), (1, [name]))

    def test_an_input_that_names_no_task_shows_neither_field(self):
        self.answered('one')
        self.assertFalse({'tasks', 'tasks_total'} & set(self.detail(self.listed()['items'][0]['id'])))


if __name__ == '__main__':
    unittest.main()
