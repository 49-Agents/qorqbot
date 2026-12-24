import json
from types import SimpleNamespace

from test_single_source import Fixture


class TaskRelayWithoutNoteTests(Fixture):
    def owner_relay(self, text, kind='explicit_owner_statement'):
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
                    'attribution': self.owner_relay(text, kind), 'summary': 'Meeting request', 'refs': refs})
        self.refused(self.invoke(self.lead, 'tasks_create', {'title': 'Missing note with summary', 'summary': 'A summary'}),
                     'A summary requires its full note')
        self.refused(self.invoke(self.lead, 'tasks_create', {'title': 'Missing note with reference', 'note_refs': refs}),
                     'Note references require a note')

    def test_update_and_complete_use_agent_relay_as_note_and_keep_explicit_note(self):
        task = self.task(self.lead, 'Check the proposal')
        relay = {'kind': 'agent_report', 'agent_id': self.worker, 'report_text': 'The draft is ready.'}
        self.ok(self.invoke(self.lead, 'tasks_update', {'task_id': task['id'], 'changes': {'overview': 'Ready for review'},
                                                        'relay': relay}))
        comments = self.comments(task)
        self.assertEqual(len(comments), 1)
        self.assertEqual((comments[0]['body'], comments[0]['author'], comments[0]['recorder'], comments[0]['attribution']),
                         (relay['report_text'], self.worker, self.lead, relay))
        self.ok(self.invoke(self.lead, 'tasks_update', {'task_id': task['id'], 'changes': {'overview': 'Reviewed'},
                                                        'note': 'I reviewed the draft.', 'relay': relay}))
        comments = self.comments(task)
        self.assertEqual((comments[-1]['body'], comments[-1]['attribution']), ('I reviewed the draft.', relay))
        completion = self.task(self.lead, 'Close the proposal')
        self.ok(self.invoke(self.lead, 'tasks_complete', {'task_id': completion['id'], 'relay': relay}))
        comments = self.comments(completion)
        self.assertEqual(len(comments), 1)
        self.assertEqual((comments[0]['body'], comments[0]['author'], comments[0]['attribution']),
                         (relay['report_text'], self.worker, relay))

    def test_relay_length_and_coordinator_authority_are_enforced(self):
        long_relay = self.owner_relay('x' * 2001)
        error = self.refused(self.invoke(self.lead, 'tasks_create', {'title': 'A long relay', 'relay': long_relay}),
            'A relayed statement longer than 2000 characters needs a note that says what it means here')
        self.assertEqual(error['message'], 'A relayed statement longer than 2000 characters needs a note that says what it means here')
        relay = self.owner_relay('x' * 2000)
        task = self.task(self.lead, 'A bounded relay', relay=relay)
        self.assertEqual(self.comments(task)[0]['body'], relay['statement_text'])
        failure = self.invoke(self.worker, 'tasks_create', {'title': 'A worker relay', 'relay': self.owner_relay('Owner words')})
        self.assertEqual((failure.status, failure.error['code'], failure.error['message']),
                         ('error', 'forbidden', 'Only the registered coordinator may relay a statement'))


if __name__ == '__main__':
    import unittest
    unittest.main()
