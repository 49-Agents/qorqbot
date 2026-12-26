"""agents_message_send accepts the inbox event id as reply_to, and sends an unusable reply target as a new message."""
from dataclasses import replace
import unittest
from uuid import uuid4

import test_named_record_scope as named

NOT_FOUND = 'the reply target was not found'
OTHER_PROJECT = 'the message you replied to is in project Alpha'
NOT_VISIBLE = 'the message you replied to is not visible to you'


class ReplyTargetTests(unittest.TestCase):
    setUp = named.NamedMessageScope.setUp
    setUp_task = named.NamedMessageScope.setUp_task
    call = named.NamedMessageScope.call

    def send(self, arguments, ctx=None, **options):
        return self.call('agents_message_send', arguments, ctx=ctx, **options)

    def delivered_event(self, message_id, agent_id):
        with self.db.read() as uow:
            row = uow.connection.execute(
                'SELECT d.event_id FROM inbox_deliveries d JOIN agent_messages m ON m.event_id=d.event_id '
                'WHERE m.id=? AND d.agent_id=?', (message_id, agent_id)).fetchone()
        return None if row is None else row['event_id']

    def test_reply_to_accepts_the_inbox_event_id_that_delivered_the_message(self):
        parent = self.send({'to_agent_id': self.peer, 'message': 'Hello'}, project_id=self.alpha)
        self.assertEqual(parent.status, 'ok', parent.to_dict())
        event_id = self.delivered_event(parent.data['message']['id'], self.peer)
        self.assertIsNotNone(event_id)
        for reply_to in (event_id, str(event_id)):
            with self.subTest(reply_to=reply_to):
                result = self.send({'reply_to': reply_to, 'message': 'Reply'}, ctx=self.peer_ctx)
                self.assertEqual(result.status, 'ok', result.to_dict())
                self.assertEqual(result.data['message']['project_id'], self.alpha)
                self.assertEqual(result.data['message']['reply_to'], parent.data['message']['id'])
                self.assertEqual(result.data['message']['thread_id'], parent.data['message']['thread_id'])
                self.assertNotIn('reply_to_ignored', result.data)

    def test_an_event_id_reply_in_another_project_selection_is_sent_as_new(self):
        parent = self.send({'to_agent_id': self.peer, 'message': 'Hello'}, project_id=self.alpha)
        event_id = self.delivered_event(parent.data['message']['id'], self.peer)
        result = self.send({'reply_to': event_id, 'message': 'Reply'}, ctx=self.peer_ctx, project_id=self.beta)
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['reply_to_ignored'], OTHER_PROJECT)
        self.assertEqual(result.data['message']['project_id'], self.beta)
        self.assertEqual(result.data['message']['recipient_id'], self.agent)
        self.assertIsNone(result.data['message']['reply_to'])

    def test_an_unknown_reply_target_with_a_named_recipient_is_sent_as_new(self):
        result = self.send({'reply_to': str(uuid4()), 'to_agent_id': self.peer, 'message': 'Hello'}, project_id=self.alpha)
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['reply_to_ignored'], NOT_FOUND)
        self.assertEqual(result.data['message']['recipient_id'], self.peer)
        self.assertEqual(result.data['message']['project_id'], self.alpha)
        self.assertIsNone(result.data['message']['reply_to'])
        self.assertEqual(result.data['message']['thread_id'], result.data['message']['id'])

    def test_an_unknown_reply_target_without_a_recipient_keeps_the_error(self):
        result = self.send({'reply_to': str(uuid4()), 'message': 'Hello'}, project_id=self.alpha)
        self.assertEqual(result.error['code'], 'validation_error', result.to_dict())
        self.assertIn('Choose another agent or provide a reply target', result.error['message'])

    def test_a_message_the_caller_cannot_see_is_sent_as_new_to_the_named_recipient(self):
        owner_ctx = replace(self.owner_ctx, project_id=self.alpha)
        note = self.send({'to_agent_id': self.peer, 'message': 'Owner note'}, ctx=owner_ctx, project_id=self.alpha)
        self.assertEqual(note.status, 'ok', note.to_dict())
        result = self.send({'reply_to': note.data['message']['id'], 'to_agent_id': self.peer, 'message': 'Hello'},
                           project_id=self.alpha)
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['reply_to_ignored'], NOT_VISIBLE)
        self.assertEqual(result.data['message']['recipient_id'], self.peer)
        self.assertIsNone(result.data['message']['reply_to'])

    def test_a_message_the_caller_cannot_see_without_a_recipient_keeps_the_error(self):
        owner_ctx = replace(self.owner_ctx, project_id=self.alpha)
        note = self.send({'to_agent_id': self.peer, 'message': 'Owner note'}, ctx=owner_ctx, project_id=self.alpha)
        self.assertEqual(note.status, 'ok', note.to_dict())
        # Nothing is inferred from an invisible message, so with no named recipient there is nowhere to send it.
        result = self.send({'reply_to': note.data['message']['id'], 'message': 'Hello'}, project_id=self.alpha)
        self.assertEqual(result.error['code'], 'validation_error', result.to_dict())
        self.assertIn('Choose another agent or provide a reply target', result.error['message'])

    def test_a_collapsed_message_stays_read_only_history(self):
        parent = self.send({'to_agent_id': self.peer, 'message': 'Hello'}, project_id=self.alpha)
        with self.db.transaction() as uow:
            # A merged principal: both participants are the same one now (see Messages.collapsed).
            uow.connection.execute('UPDATE agent_messages SET current_sender_id=? WHERE id=?',
                                   (self.peer, parent.data['message']['id']))
        result = self.send({'reply_to': parent.data['message']['id'], 'to_agent_id': self.peer, 'message': 'Reply'},
                           ctx=self.peer_ctx, project_id=self.alpha)
        self.assertEqual(result.error['code'], 'invalid_transition', result.to_dict())


if __name__ == '__main__':
    unittest.main()