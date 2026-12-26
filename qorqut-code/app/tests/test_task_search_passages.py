"""A Task search also reads what holds on the timelines of Tasks and projects, and each hit says where it holds the
searched text, of which date, with the passage."""
from dataclasses import replace
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut.domains.timeline import Timeline
from qorqut.transport.lean import Call, shape
from qorqut.transport.mcp_presentation import present
from qorqut_operations.tasks import search as matched
from qorqut_operations.timeline import filing

import task_harness

DAY = '2026-12-01T10:00:00Z'


class TaskSearchPassageTests(task_harness.Harness):
    def setUp(self):
        super().setUp()
        Timeline(NS(application=self.app, registry=self.registry)).register()

    def file(self, item, kind, text):
        """A standing entry of a Task (its read) or of a project (its id); the entry's id."""
        target = ({'type': 'project', 'id': item, 'project_id': item} if isinstance(item, str) else
                  {'type': 'task', 'id': item['id'], 'project_id': item['project_id']})
        with self.db.transaction() as uow:
            return filing.write(uow.connection, target, [{'action': 'add', 'kind': kind, 'text': text}], [],
                                created_by=self.lead, at=DAY)['entries'][0]

    def remove(self, task, entry):
        with self.db.transaction() as uow:
            filing.write(uow.connection, {'type': 'task', 'id': task['id'], 'project_id': task['project_id']},
                         [{'action': 'remove', 'entry_id': entry}], [], created_by=self.lead, at=DAY)

    def comment(self, task, text):
        result = self.invoke(self.lead, 'tasks_comment', {'task_id': task['id'], 'text': text}, task['project_id'])
        self.assertEqual(result.status, 'ok', result.to_dict())

    def search(self, text, project=None, *, ctx=None, **arguments):
        if ctx:
            result = self.app.invoke(ctx, 'tasks_list', {'search': text, **arguments},
                                     {'project_id': project} if project else {})
        else:
            result = self.invoke(self.lead, 'tasks_list', {'search': text, **arguments}, project)
        self.assertEqual(result.status, 'ok', result.to_dict())
        return result.to_dict()['data']

    def matches(self, answer):
        return {task['title']: task.get('match') for task in answer['tasks']}

    def test_a_hit_shows_what_holds_before_what_was_said(self):
        decided = self.task(self.alpha, 'Vendor choice', next_step='Ask about zephyr terms')
        self.comment(decided, 'Zephyr looked fine at first.')
        self.file(decided, 'fact', 'Zephyr needs ninety days of notice.')
        self.file(decided, 'decision', 'We do not sign with Zephyr: it is too slow.')
        said = self.task(self.alpha, 'Call notes')
        self.comment(said, 'They asked about Zephyr. ' + 'Filler words. ' * 60)
        planned = self.task(self.alpha, 'Next quarter', next_step='Ask Zephyr for the terms')
        named = self.task(self.alpha, 'Zephyr')
        replaced = self.task(self.alpha, 'Plan')
        self.file(replaced, 'progress', 'Waiting for Zephyr.')
        self.file(replaced, 'progress', 'Waiting for the bank.')
        removed = self.task(self.alpha, 'Budget')
        self.remove(removed, self.file(removed, 'fact', 'Zephyr costs a lot.'))
        answer = self.search('zephyr', self.alpha)
        found = self.matches(answer)
        self.assertEqual(set(found), {'Vendor choice', 'Call notes', 'Next quarter', 'Zephyr'})
        self.assertEqual(found['Vendor choice'], 'decision, 2026-12-01: We do not sign with Zephyr: it is too slow.')
        self.assertEqual(next(t for t in answer['tasks'] if t['id'] == decided['id'])['more_entries'], 1)
        self.assertRegex(found['Call notes'], r'^comment, \d{4}-\d\d-\d\d: They asked about Zephyr\. .*…$')
        self.assertLess(len(found['Call notes']), matched.PASSAGE + 30)
        self.assertRegex(found['Next quarter'], r'^next step, \d{4}-\d\d-\d\d: Ask Zephyr for the terms$')
        # The row already shows a title.
        self.assertIsNone(found['Zephyr'])
        self.assertNotIn('near_spellings', answer)

    def test_a_handover_note_counts_last(self):
        task = self.task(self.alpha, 'Move')
        self.comment(task, 'The Zephyr contract is in the shared folder.')
        self.comment(task, 'Handoff: Zephyr is mine no longer.')
        only = self.task(self.alpha, 'Old move')
        self.comment(only, 'Handoff: ask about Zephyr.')
        self.tasks.ports = replace(self.tasks.ports, handovers=NS(
            among=lambda uow, notes: {note['id'] for note in notes if note['body'].startswith('Handoff:')}))
        found = self.matches(self.search('zephyr', self.alpha))
        self.assertIn('The Zephyr contract is in the shared folder.', found['Move'])
        self.assertTrue(found['Move'].startswith('comment, '))
        self.assertTrue(found['Old move'].startswith('handover note, '))

    def test_a_project_whose_own_timeline_holds_it_is_a_row_of_its_own(self):
        self.task(self.alpha, 'Unrelated work')
        self.file(self.alpha, 'fact', 'Zephyr is our vendor.')
        self.file(self.alpha, 'decision', 'Leave Zephyr in spring.')
        self.file(self.beta, 'goal', 'Replace Zephyr.')
        alpha = {'id': self.alpha, 'name': 'Alpha', 'match': 'decision, 2026-12-01: Leave Zephyr in spring.', 'more_entries': 1}
        beta = {'id': self.beta, 'name': 'Beta', 'match': 'goal, 2026-12-01: Replace Zephyr.'}
        answer = self.search('zephyr', self.alpha)
        # Not the project beside it, and not one row for each Task below.
        self.assertEqual((answer['projects'], answer['tasks']), ([alpha], []))
        self.assertNotIn('near_spellings', answer)
        self.assertEqual(self.search('zephyr')['projects'], [beta, alpha])
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE projects SET parent_id=? WHERE id=?', (self.alpha, self.beta))
        self.assertEqual(self.search('zephyr', self.beta)['projects'], [beta, alpha])
        # A project row takes no Task's place, and rows past the limit are named.
        self.task(None, 'Zephyr follow-up')
        with mock.patch.object(matched, 'PROJECT_ROWS', 1):
            cut = self.search('zephyr', limit=1)
        self.assertEqual((len(cut['tasks']), cut['projects']), (1, [beta]))
        self.assertEqual(cut['projects_not_shown'], {'count': 1, 'in': [{'id': self.alpha, 'name': 'Alpha'}]})
        # Only what the caller may read, and nothing from an archived project, even one above the selected one.
        narrow = replace(self.contexts[self.lead], allowed_project_ids=frozenset({self.alpha}))
        self.assertEqual(self.search('zephyr', ctx=narrow)['projects'], [alpha])
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE projects SET archived_at=? WHERE id=?', (DAY, self.alpha))
        current = replace(self.contexts[self.lead], allowed_project_ids=frozenset({self.beta}))
        self.assertEqual(self.search('zephyr', self.beta, ctx=current)['projects'], [beta])
        # The dashboard may not read timelines, so it is shown none of their words.
        self.assertNotIn('projects', self.search('zephyr', ctx=self.contexts[self.owner]))

    def test_the_short_result_keeps_the_passages(self):
        task = self.task(self.alpha, 'Vendor choice')
        self.file(task, 'decision', 'No Zephyr.')
        self.file(self.alpha, 'fact', 'Zephyr is slow.')
        arguments = {'search': 'zephyr'}
        value = self.invoke(self.lead, 'tasks_list', arguments, self.alpha).to_dict()
        data = shape(Call(None, self.lead, None, 'tasks_list', arguments), present('tasks_list', value, 'compact'))['data']
        self.assertEqual(data['tasks'][0]['match'], 'decision, 2026-12-01: No Zephyr.')
        self.assertEqual(data['projects'][0]['match'], 'fact, 2026-12-01: Zephyr is slow.')


if __name__ == '__main__':
    unittest.main()
