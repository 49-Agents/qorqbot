"""A Signoff's pending event carries the notes written with that event."""
import json
from types import SimpleNamespace as NS
import unittest

import yaml

from qorqut.inbox.service import InboxService
from qorqut.transport.mcp_presentation import present, serialize
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import new_id, plain
from qorqut_operations.inbox.service import ENTRY_TEXT
from qorqut_operations.records import public_ids, public_inputs
from qorqut_operations.records.resources import READ_OPERATIONS, RelatedResources

import test_signoff_acknowledge as acknowledge
import test_signoff_sources as fixture


class SignoffInboxNotesTests(unittest.TestCase):
    agent = acknowledge.AcknowledgeTests.agent
    coordinator = acknowledge.AcknowledgeTests.coordinator
    post = acknowledge.AcknowledgeTests.post
    posted = acknowledge.AcknowledgeTests.posted
    respond = acknowledge.AcknowledgeTests.respond

    def setUp(self):
        fixture.SignoffSourceTests.setUp(self)
        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        self.app.registry = self.registry = registry
        host = NS(read_special=lambda *args: None, project_special=lambda *args: None)
        related = RelatedResources(self.app, NS(), host=host, read_operations=READ_OPERATIONS)
        self.inbox = InboxService(self.app, NS(related=related)).register()
        registry.freeze()
        self.worker = self.coordinator()

    def inbox_result(self):
        result = self.app.invoke(self.worker, 'inbox_list', {'scope': 'global'})
        self.assertEqual(result.status, 'ok', result.error)
        return result

    def item(self, identity, event_type='response_submitted'):
        items = plain(self.inbox_result().data)['items']
        return next(item for item in items if item['source_id'] == identity and item['event_type'] == event_type)

    def stored(self, event_id):
        with self.db.read() as uow:
            return dict(uow.connection.execute('SELECT * FROM inbox_events WHERE id=?',
                (public_inputs.inbox_event_id(uow.connection, str(event_id)),)).fetchone())

    def insert_event(self, signoff, note_ids=None):
        metadata = {} if note_ids is None else {'note_ids': note_ids}
        with self.db.transaction() as uow:
            cursor = uow.connection.execute(
                "INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,visibility_json,created_at) "
                "VALUES(NULL,'signoffs',?,?, 'legacy_note',?,?,?)",
                (signoff['id'], self.owner, signoff['title'], json.dumps(metadata), '2026-11-01T00:00:00Z'))
            uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)',
                                   (self.worker.principal_id, cursor.lastrowid))
            return public_ids.public_id(uow.connection, public_inputs.INBOX_EVENT_KIND, str(cursor.lastrowid))

    def test_owner_acknowledgement_with_note_reaches_inbox_and_text_rendering(self):
        signoff = self.posted(self.worker)
        result = self.respond(signoff, notes='Looks fine; chase Linden tomorrow.')
        self.assertEqual(result.status, 'ok', result.error)
        item = self.item(signoff['id'])
        self.assertEqual(item['entries'], [{'kind': 'note', 'text': 'Looks fine; chase Linden tomorrow.', 'by': 'Synthetic owner'}])
        self.assertEqual(item['summary'], signoff['title'])
        message_id = plain(result.data)['signoff']['decision']['message_id']
        self.assertEqual(json.loads(self.stored(item['id'])['visibility_json'])['note_ids'], [message_id])
        rendered = serialize(present('inbox_list', self.inbox_result().to_dict(), 'text'))
        shown = yaml.safe_load(rendered)
        self.assertEqual(shown['response_detail'], 'text')
        shown_item = next(row for row in shown['data']['items'] if row['id'] == item['id'])
        self.assertEqual(shown_item['entries'], item['entries'])

    def test_response_without_note_has_no_entries_or_note_ids(self):
        signoff = self.posted(self.worker)
        result = self.respond(signoff)
        self.assertEqual(result.status, 'ok', result.error)
        item = self.item(signoff['id'])
        self.assertNotIn('entries', item)
        self.assertNotIn('entries_more', item)
        self.assertNotIn('note_ids', json.loads(self.stored(item['id'])['visibility_json']))

    def test_another_agent_comment_without_a_decision_reaches_the_proposer(self):
        signoff = self.posted(self.worker)
        peer = self.agent('global-worker')
        result = self.app.invoke(peer, 'signoffs_comment',
            {'scope': 'global', 'signoff_id': signoff['id'], 'text': 'Please check the figures.'},
            {'idempotency_key': new_id()})
        self.assertEqual(result.status, 'ok', result.error)
        item = self.item(signoff['id'], 'note_added')
        self.assertEqual(item['entries'], [{'kind': 'note', 'text': 'Please check the figures.', 'by': 'global-worker'}])
        self.assertEqual(json.loads(self.stored(item['id'])['visibility_json'])['note_ids'], [plain(result.data)['note']['id']])

    def test_long_note_is_bounded_and_marked(self):
        signoff = self.posted(self.worker)
        note = 'Please check the report. ' * 40
        result = self.respond(signoff, notes=note)
        self.assertEqual(result.status, 'ok', result.error)
        self.assertEqual(self.item(signoff['id'])['entries'], [
            {'kind': 'note', 'text': note[:ENTRY_TEXT], 'truncated': True, 'by': 'Synthetic owner'}])

    def test_old_event_does_not_guess_notes_from_the_signoff(self):
        signoff = self.posted(self.worker)
        result = self.respond(signoff, notes='A later note.')
        self.assertEqual(result.status, 'ok', result.error)
        event_id = self.insert_event(signoff)
        item = next(row for row in plain(self.inbox_result().data)['items'] if row['id'] == event_id)
        self.assertNotIn('entries', item)

    def test_reader_notes_and_notes_of_other_signoffs_are_excluded(self):
        signoff = self.posted(self.worker)
        comment = self.app.invoke(self.worker, 'signoffs_comment',
            {'scope': 'global', 'signoff_id': signoff['id'], 'text': 'My own note.'}, {'idempotency_key': new_id()})
        self.assertEqual(comment.status, 'ok', comment.error)
        own_id = plain(comment.data)['note']['id']
        answer = self.respond(signoff, notes='Owner note.')
        self.assertEqual(answer.status, 'ok', answer.error)
        owner_id = plain(answer.data)['signoff']['decision']['message_id']
        other = self.posted(self.worker, key='other-report', form={'title': 'Other report'})
        other_answer = self.respond(other, notes='A different card.')
        self.assertEqual(other_answer.status, 'ok', other_answer.error)
        other_id = plain(other_answer.data)['signoff']['decision']['message_id']
        mixed_id = self.insert_event(signoff, [own_id, other_id, owner_id])
        own_only_id = self.insert_event(signoff, [own_id])
        items = {item['id']: item for item in plain(self.inbox_result().data)['items']}
        self.assertEqual(items[mixed_id]['entries'], [{'kind': 'note', 'text': 'Owner note.', 'by': 'Synthetic owner'}])
        self.assertNotIn('entries', items[own_only_id])
        self.assertNotIn('entries_more', items[own_only_id])

    def test_ten_grouped_response_notes_are_all_shown_in_capture_order(self):
        questions = [{'id': 'q' + str(index), 'prompt': 'Question ' + str(index), 'selection_mode': 'none'}
                     for index in range(10)]
        form = {'schema_version': 2, 'kind': 'question', 'title': 'Several questions',
                'explanation': 'Please answer.', 'questions': questions}
        created = self.app.invoke(self.worker, 'signoffs_input_create',
            {'scope': 'global', 'request_key': 'several', 'form': form}, {'idempotency_key': new_id()})
        self.assertEqual(created.status, 'ok', created.error)
        signoff = plain(created.data)['signoff']
        answers = [{'question_id': question['id'], 'selected_choices': [], 'notes': 'Answer ' + str(index)}
                   for index, question in enumerate(questions)]
        result = self.respond(signoff, answers=answers)
        self.assertEqual(result.status, 'ok', result.error)
        item = self.item(signoff['id'])
        with self.db.read() as uow:
            notes = [dict(row) for row in uow.connection.execute(
                'SELECT id,body FROM signoff_notes WHERE signoff_id=? ORDER BY sequence', (signoff['id'],))]
        self.assertEqual(len(notes), 10)
        self.assertEqual(json.loads(self.stored(item['id'])['visibility_json'])['note_ids'], [note['id'] for note in notes])
        self.assertEqual(item['entries'], [{'kind': 'note', 'text': note['body'], 'by': 'Synthetic owner'}
                                           for note in notes])
        self.assertNotIn('entries_more', item)

    def test_fourteen_notes_report_the_remaining_count_in_text(self):
        other = self.posted(self.worker, key='other-report', form={'title': 'Other report'})
        other_answer = self.respond(other, notes='A different card.')
        self.assertEqual(other_answer.status, 'ok', other_answer.error)
        other_id = plain(other_answer.data)['signoff']['decision']['message_id']
        signoff = self.posted(self.worker)
        peer = self.agent('global-worker')
        with self.db.transaction() as uow:
            row = self.signoffs._row(peer, signoff['id'], uow)
            own = self.signoffs.notes.append(self.worker, row, 'My own note.', uow)
            notes = [self.signoffs.notes.append(peer, row, 'Note ' + str(index), uow) for index in range(14)]
        item = self.item(signoff['id'], 'note_added')
        expected = [{'kind': 'note', 'text': note['body'], 'by': 'global-worker'} for note in notes[:12]]
        self.assertEqual(item['entries'], expected)
        self.assertEqual(item['entries_more'], 2)
        mixed_id = self.insert_event(signoff, [own['id'], other_id, *(note['id'] for note in notes)])
        mixed = next(row for row in plain(self.inbox_result().data)['items'] if row['id'] == mixed_id)
        self.assertEqual((mixed['entries'], mixed['entries_more']), (expected, 2))
        rendered = serialize(present('inbox_list', self.inbox_result().to_dict(), 'text'))
        shown = yaml.safe_load(rendered)
        shown_item = next(row for row in shown['data']['items'] if row['id'] == item['id'])
        # The compact row previews the latest notes and counts the rest, named with the read that returns them.
        self.assertEqual(shown_item['entries'], expected[-3:])
        self.assertEqual(shown_item['entries_more'], 11)
        self.assertEqual(shown_item['entries_read'], 'signoffs_notes_list')

    def test_presentation_capture_keeps_its_own_event_without_note_ids(self):
        signoff = self.posted(self.worker)
        peer = self.agent('global-worker')
        card_id = new_id()
        stamp = '2026-11-01T00:00:00Z'
        binding = {'type': 'signoff', 'id': signoff['id'], 'project_id': None}
        with self.db.transaction() as uow:
            uow.connection.execute(
                'INSERT INTO focus_cards(id,source_key,source_json,position,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                (card_id, card_id, json.dumps(binding), 1, self.owner, stamp, stamp))
        with self.db.transaction() as uow:
            row = self.signoffs._row(peer, signoff['id'], uow)
            note = self.signoffs.notes.append(peer, row, 'Check the figures.', uow)
            uow.connection.execute("INSERT INTO inbox_changes(source_type,action,actor_id,after_json) VALUES('focus_edits','update',?,?)",
                (self.owner, json.dumps({'card_id': card_id, 'fields': ['deferred_until'], 'deferred_until': stamp})))
        note_event = self.item(signoff['id'], 'note_added')
        presentation = self.item(signoff['id'], 'focus_snoozed')
        self.assertEqual(json.loads(self.stored(note_event['id'])['visibility_json'])['note_ids'], [note['id']])
        self.assertNotIn('note_ids', json.loads(self.stored(presentation['id'])['visibility_json']))
        self.assertNotIn('entries', presentation)

    def test_acknowledgement_takes_the_public_id_of_its_own_note_only(self):
        signoff = self.posted(self.worker)
        self.assertEqual(self.respond(signoff, notes='Owner note.').status, 'ok')
        other = self.posted(self.worker, key='other-report', form={'title': 'Other report'})
        self.assertEqual(self.respond(other, notes='A different card.').status, 'ok')
        event = self.item(signoff['id'])
        short = {}
        for key, identity in (('own', signoff['id']), ('other', other['id'])):
            read = self.app.invoke(self.worker, 'signoffs_get', {'scope': 'global', 'signoff_id': identity})
            self.assertEqual(read.status, 'ok', read.error)
            with self.db.transaction() as uow:
                short[key] = public_ids.public_id(uow.connection, 'record',
                                                  plain(read.data)['signoff']['decision']['message_id'])

        def acknowledge_with(message_id):
            return self.app.invoke(self.worker, 'inbox_acknowledge', {'scope': 'global', 'event_ids': [event['id']],
                'note_refs': [{'event_id': event['id'], 'message_id': message_id}]}, {'idempotency_key': new_id()})

        self.assertEqual(acknowledge_with(short['other']).error['code'], 'owner_note_unread')
        accepted = acknowledge_with(short['own'])
        self.assertEqual(accepted.status, 'ok', accepted.error)

    def test_a_received_submission_event_still_refuses_a_wrong_note(self):
        signoff = self.posted(self.worker)
        answer = self.respond(signoff, notes='Owner note.')
        self.assertEqual(answer.status, 'ok', answer.error)
        other = self.posted(self.worker, key='other-report', form={'title': 'Other report'})
        other_answer = self.respond(other, notes='A different card.')
        self.assertEqual(other_answer.status, 'ok', other_answer.error)
        event = self.item(signoff['id'])

        def acknowledge_with(**refs):
            return self.app.invoke(self.worker, 'inbox_acknowledge',
                {'scope': 'global', 'event_ids': [event['id']], **refs}, {'idempotency_key': new_id()})

        def naming(result):
            return {'note_refs': [{'event_id': event['id'],
                                   'message_id': plain(result.data)['signoff']['decision']['message_id']}]}

        first = acknowledge_with(**naming(answer))
        self.assertEqual(first.status, 'ok', first.error)
        self.assertEqual(acknowledge_with(**naming(other_answer)).error['code'], 'owner_note_unread')
        for refs in ({}, naming(answer)):
            again = acknowledge_with(**refs)
            self.assertEqual(again.status, 'ok', again.error)
            self.assertEqual([entry['event_id'] for entry in plain(again.data)['still_pending']],
                             [self.stored(event['id'])['id']])

    def test_inbox_tool_descriptions_explain_signoff_notes_and_handling(self):
        self.assertIn("A Signoff event's entries list notes written with it in the author's own words, often a new request; "
                      'truncated means the rest is on the Signoff, and entries_more is the number of further notes to read '
                      'on the Signoff.', self.registry.get('inbox_list').description)
        self.assertIn('An event with a note in entries is handled only after every request in the note is acted on or recorded.',
                      self.registry.get('inbox_acknowledge').description)


if __name__ == '__main__':
    unittest.main()
