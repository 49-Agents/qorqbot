import json
from types import SimpleNamespace

from test_single_source import Fixture


class TaskRelayWithoutNoteTests(Fixture):
    def owner_relay(self, text, kind='explicit_owner_statement'):
        """A relay as a tool takes it: no owner id, the words in ``text``."""
        return {'kind': kind, 'text': text}

    def stored_owner(self, text, kind='explicit_owner_statement'):
        """The same relay as it is stored: the server names the installation owner, the words keep their earlier field."""
        return {'kind': kind, 'owner_id': self.owner, 'statement_text': text}

    def comments(self, task):
        rows = self.rows("SELECT body,author_id,recorder_id,attribution_json,summary,refs_json FROM thread_messages "
                         "WHERE item_type='task' AND item_id=? AND kind='comment' ORDER BY rowid", task['id'])
        return [{'body': body, 'author': author, 'recorder': recorder, 'attribution': json.loads(attribution),
                 'summary': summary, 'refs': json.loads(refs)}
                for body, author, recorder, attribution, summary, refs in rows]

    def test_create_uses_each_owner_relay_as_the_note_with_summary_and_references(self):
        self.tasks.items = SimpleNamespace(resolve=lambda *args, **kwargs: {'label': 'Related task', 'state': None})
        reference = self.task(self.lead, 'A related task')
        refs = [{'type': 'task', 'id': reference['id']}]
        for kind in ('explicit_owner_statement', 'owner_intent'):
            with self.subTest(kind=kind):
                text = 'Please arrange the meeting: ' + kind
                task = self.task(self.lead, 'Meeting ' + kind, relay=self.owner_relay(text, kind),
                                 summary='Meeting request', note_refs=refs)
                comments = self.comments(task)
                self.assertEqual(len(comments), 1)
                self.assertEqual(comments[0], {'body': text, 'author': self.owner, 'recorder': self.lead,
                    'attribution': self.stored_owner(text, kind), 'summary': 'Meeting request', 'refs': refs})
        self.refused(self.invoke(self.lead, 'tasks_create', {'title': 'Missing note with summary', 'summary': 'A summary'}),
                     'A summary requires its full note')
        self.refused(self.invoke(self.lead, 'tasks_create', {'title': 'Missing note with reference', 'note_refs': refs}),
                     'Note references require a note')

    def test_update_and_complete_use_agent_relay_as_note_and_keep_explicit_note(self):
        task = self.task(self.lead, 'Check the proposal')
        relay = {'kind': 'agent_report', 'agent_id': self.worker, 'text': 'The draft is ready.'}
        stored = {'kind': 'agent_report', 'agent_id': self.worker, 'report_text': 'The draft is ready.'}
        self.ok(self.invoke(self.lead, 'tasks_update', {'task_id': task['id'], 'changes': {'overview': 'Ready for review'},
                                                        'relay': relay}))
        comments = self.comments(task)
        self.assertEqual(len(comments), 1)
        self.assertEqual((comments[0]['body'], comments[0]['author'], comments[0]['recorder'], comments[0]['attribution']),
                         (relay['text'], self.worker, self.lead, stored))
        self.ok(self.invoke(self.lead, 'tasks_update', {'task_id': task['id'], 'changes': {'overview': 'Reviewed'},
                                                        'note': 'I reviewed the draft.', 'relay': relay}))
        comments = self.comments(task)
        self.assertEqual((comments[-1]['body'], comments[-1]['attribution']), ('I reviewed the draft.', stored))
        completion = self.task(self.lead, 'Close the proposal')
        self.ok(self.invoke(self.lead, 'tasks_complete', {'task_id': completion['id'], 'relay': relay}))
        comments = self.comments(completion)
        self.assertEqual(len(comments), 1)
        self.assertEqual((comments[0]['body'], comments[0]['author'], comments[0]['attribution']),
                         (relay['text'], self.worker, stored))

    def test_relay_length_and_coordinator_authority_are_enforced(self):
        long_relay = self.owner_relay('x' * 2001)
        error = self.refused(self.invoke(self.lead, 'tasks_create', {'title': 'A long relay', 'relay': long_relay}),
            'A relayed statement longer than 2000 characters needs a note that says what it means here')
        self.assertEqual(error['message'], 'A relayed statement longer than 2000 characters needs a note that says what it means here')
        relay = self.owner_relay('x' * 2000)
        task = self.task(self.lead, 'A bounded relay', relay=relay)
        self.assertEqual(self.comments(task)[0]['body'], relay['text'])
        failure = self.invoke(self.worker, 'tasks_create', {'title': 'A worker relay', 'relay': self.owner_relay('Owner words')})
        self.assertEqual((failure.status, failure.error['code'], failure.error['message']),
                         ('error', 'forbidden', 'Only the registered coordinator may relay a statement'))

    def test_where_the_words_were_said_is_stored_as_the_source(self):
        relay = {**self.owner_relay('Book the room'), 'from': 'thread', 'message_id': 'm-1'}
        task = self.task(self.lead, 'Book the room', relay=relay)
        self.assertEqual(self.comments(task)[0]['attribution'],
                         {**self.stored_owner('Book the room'), 'source': {'provider': 'thread', 'message_id': 'm-1'}})

    def test_a_relay_is_refused_without_its_agent_text_or_known_fields(self):
        for relay, message in (({'kind': 'agent_report', 'text': 'Done.'}, 'An agent_report relay needs agent_id'),
                               ({'kind': 'explicit_owner_statement', 'text': '   '}, None),
                               ({**self.owner_relay('Hi'), 'owner_id': 'someone-else'}, None)):
            with self.subTest(relay=relay):
                failure = self.invoke(self.lead, 'tasks_create', {'title': 'A refused relay', 'relay': relay})
                self.assertEqual(failure.status, 'error')
                if message:
                    self.assertIn(message, failure.error['message'])

    def test_a_relay_of_the_wrong_shape_names_the_field_and_the_shape(self):
        owner = '{"relay": {"kind": "explicit_owner_statement", "text": "what the owner said"}}'
        report = ('{"relay": {"kind": "agent_report", "text": "what the agent reported", '
                  '"agent_id": "the reporting agent\'s id"}}')
        task = self.task(self.lead, 'A comment')
        for relay, message in (
                ({'kind': 'explicit_owner_statement'},
                 'relay.text is required for an explicit_owner_statement relay: ' + owner),
                ({'kind': 'agent_report', 'agent_id': self.worker}, 'relay.text is required for an agent_report relay: ' + report),
                ({'text': 'The owner said so'},
                 'relay.kind is required (explicit_owner_statement, owner_intent or agent_report): ' + owner),
                ({'kind': 'nonsense', 'text': 'x'},
                 'relay.kind is not one of explicit_owner_statement, owner_intent or agent_report: ' + owner),
                # The call that was failing: the words under a field the relay does not have.
                ({'kind': 'explicit_owner_statement', 'quote': 'The owner said so'},
                 'relay.text is required for an explicit_owner_statement relay; relay.quote is not a relay field: ' + owner)):
            with self.subTest(relay=relay):
                for operation, arguments in (('tasks_create', {'title': 'A refused relay'}),
                                             ('tasks_comment', {'task_id': task['id'], 'text': 'A note'})):
                    failure = self.invoke(self.lead, operation, {**arguments, 'relay': relay})
                    self.assertEqual((failure.status, failure.error['code']), ('error', 'validation_error'), failure.to_dict())
                    self.assertEqual(failure.error['message'], message)
        # A refusal that is not the relay's keeps the operation's own message, field path and all.
        title = self.invoke(self.lead, 'tasks_create', {'title': '', 'relay': self.owner_relay('Owner words')})
        self.assertEqual(title.error['message'], 'Operation arguments are invalid')
        self.assertIn('title', title.error['field_errors'])

    def test_a_relay_in_the_earlier_shape_from_a_prepared_plan_still_attributes(self):
        from qorqut_operations.discussion import threads
        self.assertEqual(threads.relay_text({'kind': 'agent_report', 'report_text': 'Old report'}), 'Old report')
        self.assertEqual(threads.relay_text({'kind': 'owner_intent', 'statement_text': 'Old intent'}), 'Old intent')
        self.assertEqual(threads._relay_source({'source': {'provider': 'claude', 'session_id': None}}), {'provider': 'claude'})

    def test_the_relay_definition_is_one_flat_shape(self):
        from qorqut_operations.discussion import threads
        self.assertNotIn('oneOf', threads.RELAY)
        self.assertEqual(threads.RELAY['required'], ['kind', 'text'])
        self.assertEqual(set(threads.RELAY['properties']), {'kind', 'text', 'agent_id', 'from', 'message_id'})
        self.assertLess(len(json.dumps(threads.RELAY)), 900)


if __name__ == '__main__':
    import unittest
    unittest.main()
