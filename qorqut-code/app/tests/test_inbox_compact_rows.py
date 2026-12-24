"""Compact inbox and message rows: what an agent needs for its next step, and where the rest is read."""
import copy
import json
import unittest

import yaml

from qorqut.transport.mcp_presentation import bound, internal_ids, named, present, serialize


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

    def test_submission_state_and_note_flag_are_only_the_authorized_fields(self):
        for status in ('pending', 'processing', 'blocked', 'handled', 'unavailable'):
            with self.subTest(status=status):
                row = event(source_type='signoffs', submission_id='submission-1', submission_status=status,
                            response_note_id='not-a-receipt', submission_schema_version=1)
                compact = self.rows(row)['data']['items'][0]
                self.assertEqual((compact['submission_id'], compact['submission_status']), ('submission-1', status))
                self.assertNotIn('has_owner_note', compact)
                self.assertNotIn('response_note_id', compact)
                self.assertNotIn('submission_schema_version', compact)

    def test_new_mail_in_compact_and_text_is_a_header_index_not_a_payload(self):
        mailbox = {'address': 'me@example.org', 'count': 2, 'messages': [
            {'sender': 'Sender', 'subject': '', 'body': 'not in the index'}]}
        mail = {'count': 3, 'shown': 1, 'more': 2, 'mailboxes': [mailbox,
                {'address': 'other@example.org', 'count': 1, 'messages': []}], 'payload': 'not in the index'}
        item = event(source_type='mail_arrivals', event_type='new_mail', mail=mail)
        value = {'status': 'ok', 'data': {'items': [item]}}
        before = copy.deepcopy(value)
        for detail in ('compact', 'text'):
            wire = serialize(present('inbox_list', value, detail))
            shown = yaml.safe_load(wire)['data']['items'][0]
            self.assertEqual(shown['mail'], {'count': 3, 'shown': 1, 'more': 2, 'mailboxes': [
                {'address': 'me@example.org', 'count': 2, 'messages': [{'sender': 'Sender', 'subject': ''}]},
                {'address': 'other@example.org', 'count': 1, 'messages': []}]})
            self.assertNotIn('not in the index', wire)
        self.assertEqual(present('inbox_list', value, 'full'), before)
        self.assertNotIn('mail', self.rows(event(mail=mail))['data']['items'][0])

    def test_submission_facts_are_kept_and_never_added(self):
        facts = {'submission_id': 'submission-1', 'submission_status': 'pending', 'has_owner_note': True, 'outcome_decision': {'outcome_id': 'outcome-1'}}
        submitted, ordinary = self.rows(event(source_type='signoffs', **facts), event())['data']['items']
        self.assertEqual({key: submitted[key] for key in facts}, facts)
        self.assertFalse(set(facts) & set(ordinary))

    def test_page_cursor_survives_the_compact_row(self):
        value = {'status': 'ok', 'data': {'items': [event()], 'next_cursor': 20}}
        self.assertEqual(present('inbox_list', value)['data']['next_cursor'], 20)

    def test_the_cut_cursor_never_skips_the_unseen_tail(self):
        data = [event(id=i, message=message(is_owner=True, body='x' * 6800)) for i in range(1, 21)]
        for domain_cursor in (None, 20):
            for detail in ('compact', 'text'):
                raw = {'status': 'ok', 'data': {'items': data, 'next_cursor': domain_cursor}}
                page = present('inbox_list', raw, detail)
                view, notice = bound(page, operation='inbox_list', narrowing=('limit',))
                ids = [row['id'] for row in view['data']['items']]
                self.assertLess(len(ids), len(data))
                self.assertEqual(view['data']['next_cursor'], ids[-1])
                self.assertEqual(notice['retry'], {'limit': len(ids)})
                continued = [row['id'] for row in data if row['id'] > view['data']['next_cursor']]
                self.assertEqual(ids + continued, list(range(1, 21)))
                self.assertEqual(raw['data']['next_cursor'], domain_cursor)

    def test_truncated_headers_keep_accurate_counts_and_addressable_recovery(self):
        # The JSON-encoded non-ASCII samples hit the wire limit in one event.
        boxes = [{'address': str(i), 'count': 10, 'messages': [
            {'sender': '名' * 120, 'subject': '題' * 200} for _ in range(10)]} for i in (1, 2)]
        mail = {'count': 20, 'shown': 20, 'more': 0, 'mailboxes': boxes}
        raw = {'status': 'ok', 'data': {'items': [event(id=25, source_type='mail_arrivals',
            event_type='new_mail', mail=mail)], 'next_cursor': 25}}
        page = present('inbox_list', raw)
        view, notice = bound(page, operation='inbox_list', narrowing=('limit',), budget=10000)
        index = view['data']['items'][0]['mail']
        visible = sum(len(box['messages']) for box in index['mailboxes'])
        self.assertLess(visible, 20)
        self.assertEqual((index['shown'], index['more']), (visible, 20 - visible))
        self.assertEqual(index['read'], {'operation': 'inbox_list',
                                        'arguments': {'after': 24, 'limit': 1, 'response_detail': 'text'}})
        self.assertEqual(view['data']['next_cursor'], 25)
        self.assertNotIn('retry', notice)
        self.assertIn('authorized mailbox', notice['note'])
        self.assertIn('standalone', notice['note'])
        reread = present('inbox_list', raw, index['read']['arguments']['response_detail'])
        text, cut = bound(reread, operation='inbox_list', narrowing=('limit',), budget=10000)
        self.assertIsNone(cut)
        self.assertEqual(yaml.safe_load(serialize(text))['data']['items'][0]['mail'], mail)
        self.assertEqual(page['data']['items'][0]['mail']['shown'], 20)

    def test_uuid_like_mail_header_is_not_a_record_id(self):
        uuid_text = '3b4c5d6e-0000-4000-8000-000000000012'
        source_id = '4c5d6e7f-0000-4000-8000-000000000013'
        mail = {'count': 1, 'mailboxes': [{'address': 'owner@example.test', 'count': 1,
            'messages': [{'sender': 'Sender', 'subject': uuid_text}]}]}
        row = event(source_type='mail_arrivals', event_type='new_mail', source_id=source_id, mail=mail)
        value = {'status': 'ok', 'data': {'items': [row]}}
        for detail in ('compact', 'text', 'full'):
            index = present('inbox_list', value, detail)
            self.assertIn(('record', source_id), internal_ids(index, 'inbox_list'))
            self.assertNotIn(('record', uuid_text), internal_ids(index, 'inbox_list'))
            renamed = named(index, {source_id: 'actual', uuid_text: 'not-a-header'}, 'inbox_list')
            shown = renamed['data']['items'][0]
            self.assertEqual(shown['source_id'], 'actual')
            self.assertEqual(shown['mail']['mailboxes'][0]['messages'][0]['subject'], uuid_text)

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
