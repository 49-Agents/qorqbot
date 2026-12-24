"""Pending inbox pagination through the registered operation and real visibility checks."""
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import new_id, plain
from qorqut_operations.records.public_inputs import inbox_event_id
import test_inbox_signoff_notes as fixture

STAMP = '2026-12-15T00:00:00Z'


class PendingInboxTests(unittest.TestCase):
    setUp = fixture.SignoffInboxNotesTests.setUp
    agent = fixture.SignoffInboxNotesTests.agent
    coordinator = fixture.SignoffInboxNotesTests.coordinator
    post = fixture.SignoffInboxNotesTests.post
    posted = fixture.SignoffInboxNotesTests.posted
    respond = fixture.SignoffInboxNotesTests.respond

    def page(self, *, reader=None, **args):
        result = self.app.invoke(reader or self.worker, 'inbox_list', {'scope': 'global', **args})
        self.assertEqual(result.status, 'ok', result.error)
        data = plain(result.data)
        data.pop('status', None)  # the summary counts, covered by its own tests
        # Events are shown by their public ID; these checks compare the stored integer IDs.
        with self.db.read() as uow:
            for item in data.get('items', ()):
                item['id'] = inbox_event_id(uow.connection, str(item['id']))
        return data

    def response(self, key, *, blank=False, received=False):
        card = self.posted(self.worker, key=key)
        result = self.respond(card, **({} if blank else {'notes': key}))
        self.assertEqual(result.status, 'ok', result.error)
        submission = plain(result.data)['signoff']['decision']['submission_id']
        with self.db.transaction() as uow:
            event = uow.connection.execute('SELECT event_id FROM signoff_submission_state WHERE submission_id=?',
                                           (submission,)).fetchone()[0]
            if received:
                # Model a historical receipt, not a handling decision.
                changed = uow.connection.execute(
                    'UPDATE inbox_deliveries SET acknowledged_at=(SELECT created_at FROM inbox_events WHERE id=?) '
                    'WHERE agent_id=? AND event_id=?', (event, self.worker.principal_id, event))
                self.assertEqual(changed.rowcount, 1)
        return event

    def test_visible_cursor_crosses_a_full_page_of_now_denied_tasks(self):
        lead = self.response('lead')
        with self.db.transaction() as uow:
            for _ in range(201):
                event = uow.connection.execute(
                    "INSERT INTO inbox_events(source_type,source_id,event_type,summary,created_at) "
                    "VALUES('tasks','work','updated','Task update',?)", (STAMP,)).lastrowid
                uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)',
                                       (self.worker.principal_id, event))
        first, second = self.response('first'), self.response('second')
        self.policy.modes['tasks_get'] = 'deny'
        cursor = 0
        for expected, following in ((lead, lead), (first, first), (second, None)):
            page = self.page(after=cursor, limit=1)
            self.assertEqual([item['id'] for item in page['items']], [expected])
            self.assertEqual(page['next_cursor'], following)
            cursor = following
        # Nothing past the last cursor; an owner answer still unfinished comes back at the top, at most half the page.
        later = self.page(after=second)
        self.assertEqual(later['next_cursor'], None)
        self.assertTrue(set(item['id'] for item in later['items']) <= {lead, first, second})
        del self.policy.modes['tasks_get']
        self.assertEqual(self.page(after=lead, limit=1)['items'][0]['source_type'], 'tasks')

    def test_delivery_and_unresolved_submission_are_a_recipient_scoped_union(self):
        historical = self.response('received', received=True)
        self.response('settled', blank=True, received=True)
        both = self.response('both')
        delivery_only = self.response('blank', blank=True)
        page = self.page()
        self.assertEqual([item['id'] for item in page['items']], [historical, both, delivery_only])
        self.assertIsNone(page['next_cursor'])
        self.assertEqual([item['submission_status'] for item in page['items']], ['pending', 'pending', 'handled'])
        self.assertEqual(page['items'][0]['entries'][0]['text'], 'received')
        first_page = self.page(limit=2)
        self.assertEqual(first_page, {'items': page['items'][:2], 'next_cursor': both})
        rest = self.page(after=first_page['next_cursor'], limit=2)
        self.assertIsNone(rest['next_cursor'])
        # An owner answer still unfinished before the cursor comes back first, at most half the page.
        self.assertEqual(rest['items'][-1:], page['items'][2:])
        self.assertTrue(all(item in page['items'][:2] for item in rest['items'][:-1]) and len(rest['items']) <= 2)
        empty = {'items': [], 'next_cursor': None}
        peer = self.agent('global-worker')
        with self.db.read() as uow:
            event = uow.connection.execute('SELECT * FROM inbox_events WHERE id=?', (historical,)).fetchone()
            self.assertTrue(self.inbox.event_visible(peer, event, uow))  # Read access alone isn't a delivery.
        self.assertEqual(self.page(reader=peer), empty)
        self.policy.modes['signoffs_get'] = 'deny'
        self.assertEqual(self.page(), empty)
        del self.policy.modes['signoffs_get']
        self.assertEqual(self.page(), page)

    def test_acknowledged_processing_and_blocked_submissions_stay_pending(self):
        self.signoffs.clock = lambda: STAMP
        event = self.response('received', received=True)
        item, = self.page()['items']
        args = {'scope': 'global', 'signoff_id': item['source_id'], 'submission_id': item['submission_id']}

        def check(status):
            with self.subTest(status=status):
                with self.db.read() as uow:
                    delivery = uow.connection.execute(
                        'SELECT acknowledged_at FROM inbox_deliveries WHERE agent_id=? AND event_id=?',
                        (self.worker.principal_id, event)).fetchone()
                self.assertIsNotNone(delivery['acknowledged_at'])
                self.assertEqual([(item['id'], item['submission_status']) for item in self.page()['items']],
                                 [(event, status)])

        claim = self.app.invoke(self.worker, 'signoffs_submission_claim', {**args, 'handler_version': 'test-v1'},
                                {'idempotency_key': new_id()})
        self.assertEqual(claim.status, 'ok', claim.error)
        check('processing')
        generation = plain(claim.data)['submission']['processing']['generation']
        blocked = self.app.invoke(self.worker, 'signoffs_submission_block',
                                  {**args, 'generation': generation, 'reason': 'Waiting for verification'},
                                  {'idempotency_key': new_id()})
        self.assertEqual(blocked.status, 'ok', blocked.error)
        check('blocked')


if __name__ == '__main__':
    unittest.main()
