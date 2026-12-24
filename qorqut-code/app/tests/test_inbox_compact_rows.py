"""Compact inbox and message rows: what an agent needs for its next step, and where the rest is read."""
import copy
import json
import unittest

from qorqut.transport.mcp_presentation import present, serialize


BODY = 'b' * 900
OWNER_BODY = 'o' * 900
OUTCOME = 'y' * 500
LONG_ENTRY = 'e' * 400
SHORT_ENTRY = 'short note'


def message(**fields):
    return {'id': 'message-1', 'event_id': 7, 'thread_id': 'thread-1', 'reply_to': None,
        'sender_id': 'sender-1', 'sender_name': 'Sender', 'recipient_id': 'recipient-1', 'recipient_name': 'Recipient',
        'current_sender_id': 'sender-1', 'current_sender_name': 'Sender',
        'current_recipient_id': 'recipient-1', 'current_recipient_name': 'Recipient',
        'counterpart_id': 'sender-1', 'body': BODY, 'summary': 'A summary', 'created_at': '2026-12-10T00:00:00Z',
        'acknowledged_at': None, 'outcome': None, 'author_id': 'sender-1', 'recorder_id': 'sender-1',
        'recorder_name': 'Sender', 'attribution': {'kind': 'self'}, 'is_owner': False, **fields}


def event(**fields):
    return {'id': 7, 'source_type': 'agent_messages', 'source_id': 'message-1', 'event_type': 'direct_message',
        'summary': 'A direct message', 'created_at': '2026-12-10T00:00:00Z', 'project_id': 'project-1',
        'project_slug': 'project-slug', 'actor_name': 'Owner', 'visibility_json': '{}', **fields}


def entries(count, text=LONG_ENTRY):
    return [{'kind': 'note', 'text': f'{index} {text}', 'by': 'Owner'} for index in range(count)]


class InboxCompactRowTests(unittest.TestCase):
    def rows(self, *items):
        return present('inbox_list', {'status': 'ok', 'data': {'items': list(items), 'next_cursor': None}})

    def test_row_keeps_the_next_step_and_one_project_spelling(self):
        shown = self.rows(event())['data']['items'][0]
        self.assertEqual({key: shown[key] for key in ('id', 'source_type', 'source_id', 'event_type', 'project_id',
                                                      'actor_name', 'created_at', 'summary')},
            {'id': 7, 'source_type': 'agent_messages', 'source_id': 'message-1', 'event_type': 'direct_message',
             'project_id': 'project-1', 'actor_name': 'Owner', 'created_at': '2026-12-10T00:00:00Z',
             'summary': 'A direct message'})
        self.assertNotIn('project_slug', shown)
        self.assertNotIn('visibility_json', shown)

    def test_page_cursor_survives_the_compact_row(self):
        value = {'status': 'ok', 'data': {'items': [event()], 'next_cursor': 20}}
        self.assertEqual(present('inbox_list', value)['data']['next_cursor'], 20)

    def test_pending_event_keeps_the_latest_three_entries_bounded(self):
        shown = self.rows(event(source_type='tasks', source_id='task-1', entries=entries(5)))['data']['items'][0]
        self.assertEqual([entry['text'] for entry in shown['entries']],
                         [(f'{index} ' + LONG_ENTRY)[:300] for index in (2, 3, 4)])
        self.assertTrue(all(entry['truncated'] for entry in shown['entries']))
        self.assertTrue(all(entry['by'] == 'Owner' for entry in shown['entries']))
        self.assertEqual(shown['entries_more'], 2)
        self.assertEqual(shown['entries_read'], 'tasks_get')

    def test_signoff_entries_count_the_rest_and_name_their_read(self):
        shown = self.rows(event(source_type='signoffs', source_id='signoff-1', entries=entries(3), entries_more=9))
        shown = shown['data']['items'][0]
        self.assertEqual(len(shown['entries']), 3)
        self.assertEqual(shown['entries_more'], 9)
        self.assertEqual(shown['entries_read'], 'signoffs_notes_list')

    def test_a_short_entry_list_is_shown_whole_and_unmarked(self):
        shown = self.rows(event(source_type='tasks', source_id='task-1',
                                entries=[{'kind': 'system', 'text': SHORT_ENTRY}]))['data']['items'][0]
        self.assertEqual(shown['entries'], [{'kind': 'system', 'text': SHORT_ENTRY}])
        self.assertNotIn('entries_more', shown)
        self.assertNotIn('entries_read', shown)

    def test_owner_message_body_is_verbatim_and_another_body_is_bounded(self):
        owner = self.rows(event(message=message(body=OWNER_BODY, is_owner=True)))['data']['items'][0]['message']
        self.assertEqual(owner['body'], OWNER_BODY)
        self.assertTrue(owner['is_owner'])
        self.assertNotIn('body_cut', owner)
        other = self.rows(event(message=message()))['data']['items'][0]['message']
        self.assertEqual(other['body'], BODY[:300])
        self.assertEqual(other['body_cut'], {'characters': len(BODY), 'read': 'response_detail=full'})
        self.assertNotIn('is_owner', other)
        self.assertEqual((other['id'], other['thread_id'], other['sender_id'], other['counterpart_id']),
                         ('message-1', 'thread-1', 'sender-1', 'sender-1'))
        self.assertNotIn('reply_to', other)
        self.assertNotIn('acknowledged_at', other)
        self.assertNotIn('current_sender_id', other)

    def test_acknowledgement_outcome_is_bounded(self):
        shown = self.rows(event(message=message(outcome=OUTCOME)))['data']['items'][0]['message']
        self.assertEqual(shown['outcome'], OUTCOME[:300])
        self.assertEqual(shown['outcome_cut'], {'characters': len(OUTCOME), 'read': 'response_detail=full'})

    def test_reminder_pointer_stays_a_bounded_pointer(self):
        shown = self.rows(event(source_type='reminders', reminder={'reminder_id': 'r-1', 'occurrence_id': 2,
            'revision': 3, 'due_at': '2026-12-10T09:00:00Z', 'time_critical': True, 'project_id': 'project-1',
            'payload': 'x' * 5000}))['data']['items'][0]
        self.assertEqual(shown['reminder'], {'reminder_id': 'r-1', 'occurrence_id': 2, 'revision': 3,
            'due_at': '2026-12-10T09:00:00Z', 'time_critical': True, 'project_id': 'project-1'})

    def test_presentation_does_not_change_the_canonical_result(self):
        value = {'status': 'ok', 'data': {'items': [event(message=message(), entries=entries(5))]}}
        before = copy.deepcopy(value)
        present('inbox_list', value, 'compact')
        self.assertEqual(value, before)

    def test_full_detail_is_unchanged(self):
        value = {'status': 'ok', 'data': {'items': [event(message=message(), entries=entries(5))]}}
        self.assertEqual(present('inbox_list', value, 'full'), value)


class MessagesCompactRowTests(unittest.TestCase):
    def history(self, *items, next_cursor=None):
        return present('agents_messages_list', {'status': 'ok', 'data': {'items': list(items),
                                                                         'next_cursor': next_cursor}})

    def test_history_row_bounds_another_body_and_keeps_the_cursor(self):
        shown = self.history(message(), message(id='message-2', body='short', outcome=OUTCOME), next_cursor=9)
        first, second = shown['data']['items']
        self.assertEqual(first['body'], BODY[:300])
        self.assertEqual(first['body_cut'], {'characters': len(BODY), 'read': 'response_detail=full'})
        self.assertEqual(second['body'], 'short')
        self.assertNotIn('body_cut', second)
        self.assertEqual(second['outcome_cut'], {'characters': len(OUTCOME), 'read': 'response_detail=full'})
        self.assertEqual(shown['data']['next_cursor'], 9)

    def test_history_row_keeps_an_owner_body_whole(self):
        shown = self.history(message(body=OWNER_BODY, is_owner=True))['data']['items'][0]
        self.assertEqual(shown['body'], OWNER_BODY)
        self.assertNotIn('body_cut', shown)

    def test_history_full_detail_is_unchanged(self):
        value = {'status': 'ok', 'data': {'items': [message()], 'next_cursor': None}}
        self.assertEqual(present('agents_messages_list', value, 'full'), value)


class InboxAcknowledgementTests(unittest.TestCase):
    def test_acknowledgement_result_is_already_a_short_receipt(self):
        value = {'status': 'ok', 'data': {'acknowledged': [7, 8], 'unavailable': [9]}}
        self.assertEqual(present('inbox_acknowledge', value), value)
        self.assertLess(len(serialize(value)), 200)
        self.assertEqual(json.loads(serialize(value))['data'], {'acknowledged': [7, 8], 'unavailable': [9]})


if __name__ == '__main__':
    unittest.main()