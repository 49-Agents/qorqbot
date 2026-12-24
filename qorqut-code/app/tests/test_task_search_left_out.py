"""A Task search that lists nothing holding its text says where the text stands (``left_out``) or how it may be spelled
(``near_spellings``), from the scopes the caller may list Tasks in and from no other."""
from dataclasses import replace
import unittest
from unittest import mock
from uuid import uuid4

from qorqut.transport.mcp_presentation import present
from qorqut_operations.tasks.operations import TaskOperations

import test_task_records_list as records

FAR = '2099-01-01T00:00:00Z'


class TaskSearchLeftOutTests(unittest.TestCase):
    setUp = records.Harness.setUp
    create = records.Harness.create
    set = records.Harness.set
    ok = records.Harness.ok

    def comment(self, task, text):
        ctx = replace(self.agent_ctx, allowed_project_ids=self.owner_ctx.allowed_project_ids)
        project = {'project_id': task['project_id']} if task['project_id'] else {}
        self.ok(self.app.invoke(ctx, 'tasks_comment', {'task_id': task['id'], 'text': text, **({} if project else {'scope': 'global'})},
                                {'idempotency_key': str(uuid4()), **project}))

    def search(self, text, *, ctx=None, **arguments):
        project = {'project_id': arguments.pop('project_id')} if arguments.get('project_id') else {}
        return self.ok(self.app.invoke(ctx or self.agent_ctx, 'tasks_list', {'search': text, **arguments}, project))

    def where(self, answer):
        return {entry['why']: entry['matches'] for entry in answer.get('left_out', ())}

    def words(self, answer):
        return [word['written'] for word in answer.get('near_spellings', {}).get('words', ())]

    def test_every_offered_call_shows_the_tasks_it_counts(self):
        parent = self.create(self.alpha, 'Launch')
        hidden = {
            'closed': self.create(self.alpha, 'Verlo quote'), 'closed too': self.create(self.alpha, 'Verlo invoice'),
            'snoozed': self.create(self.alpha, 'Verlo call', snoozed_until=FAR),
            'both': self.create(self.alpha, 'Verlo refund', snoozed_until=FAR), 'archived': self.create(self.alpha, 'Verlo draft')}
        for name in ('closed', 'closed too', 'both'):
            self.set(hidden[name], status='done')
        self.set(hidden['archived'], archived=1)
        self.set(self.create(self.beta, 'Verlo contract', due='2026-12-01', tags=['legal']), status='waiting')
        self.set(self.create(self.beta, 'Old Verlo contract', snoozed_until=FAR), status='done')
        self.comment(self.create(None, 'Weekly review'), 'Verlo answered.')
        calls = [({'project_id': self.alpha, 'include_closed': False},
                  {'closed': 2, 'snoozed': 1, 'snoozed, closed': 1, 'archived': 1, 'in project Beta': 2, 'in Global': 1}),
                 ({'project_id': self.alpha, 'parent_id': parent['id'], 'tags': ['none'], 'snooze_filter': 'all', 'include_archived': True},
                  {'parent_id, tags': 5, 'in project Beta': 2, 'in Global': 1}),
                 ({'project_id': self.alpha, 'statuses': ['blocked'], 'assignee_id': self.worker, 'due_before': '2026-11-01',
                   'include_paused': False, 'task_type': 'story', 'blocked': True, 'include_archived': True, 'snooze_filter': 'snoozed'}, None),
                 ({'scope': 'global', 'snooze_filter': 'snoozed'}, {'not snoozed': 1, 'in project Alpha': 5, 'in project Beta': 2})]
        for arguments, expected in calls:
            with self.subTest(arguments=arguments):
                answer = self.search('verlo', **arguments)
                self.assertEqual(answer['tasks'], [])
                self.assertNotIn('near_spellings', answer)
                if expected is not None:
                    counted = self.where(answer)
                    rest = {why: n for why, n in counted.items() if why.endswith('more places')}
                    self.assertEqual(sum(counted.values()), sum(expected.values()))
                    self.assertLessEqual({(k, v) for k, v in counted.items() if k not in rest}, set(expected.items()))
                for entry in answer['left_out']:
                    if entry['why'].endswith('more places'):
                        continue
                    again = {**{key: value for key, value in arguments.items() if key not in entry.get('without', ())}, **entry.get('with', {})}
                    shown = self.search('verlo', **again)
                    ids = {task['id'] for task in shown['tasks']}
                    self.assertLessEqual({place['id'] for place in entry['in']}, ids, entry)
                    self.assertGreaterEqual(len(ids), entry['matches'], entry)
                    if entry['why'].startswith('in '):
                        self.assertEqual(len(ids), entry['matches'], entry)

    def test_no_scope_the_caller_may_not_list_is_counted_named_or_felt(self):
        self.create(self.gamma, 'Verlo in Gamma')
        self.create(self.beta, 'Verlo in Beta')
        self.create(self.beta, 'Brennik in Beta')
        self.create(None, 'Verlo and Brennik in Global')
        self.comment(self.create(self.gamma, 'Notes'), 'Brenik called.')
        # Gamma is outside the agent's reach, and a comment there does not silence the spelling found elsewhere.
        self.assertEqual(self.where(self.search('verlo', project_id=self.alpha)), {'in Global': 1, 'in project Beta': 1})
        alike = self.search('Brenik', project_id=self.alpha)
        self.assertEqual([(place['project_id'], place['project_name']) for place in alike['near_spellings']['words'][0]['in']],
                         [(None, 'Global'), (self.beta, 'Beta')])
        # A policy that denies tasks_list in Beta denies this too, and so does losing the Global capability.
        self.policy.modes[self.coordinator, self.beta, 'tasks_list'] = 'deny'
        self.assertEqual(self.where(self.search('verlo', project_id=self.alpha)), {'in Global': 1})
        narrow = replace(self.agent_ctx, global_capabilities=frozenset())
        for text in ('verlo', 'Brenik'):
            self.assertEqual(self.search(text, ctx=narrow, project_id=self.alpha), {'tasks': [], 'next_cursor': None})
        # The owner reaches every project that is not archived, an owner session only its own.
        self.assertEqual(set(self.where(self.search('verlo', ctx=self.owner_ctx, project_id=self.alpha))),
                         {'in Global', 'in project Beta', 'in project Gamma'})
        session = replace(self.owner_ctx, owner_session_project_id=self.alpha, source='mcp')
        self.assertEqual(self.search('verlo', ctx=session, project_id=self.alpha), {'tasks': [], 'next_cursor': None})
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE projects SET archived_at='2026-12-01T00:00:00Z' WHERE id=?", (self.gamma,))
        self.assertNotIn('in project Gamma', self.where(self.search('verlo', ctx=self.owner_ctx, project_id=self.alpha)))

    def test_a_list_of_hits_inside_other_words_names_the_word_or_its_spelling(self):
        self.create(None, 'Write to novaskel@example.com')
        self.create(self.beta, 'Call Vasek back', overview='Ready')
        answer = self.search('vask', scope='global')
        self.assertEqual([task['title'] for task in answer['tasks']], ['Write to novaskel@example.com'])
        self.assertEqual(self.words(answer), ['Vasek'])
        self.assertNotIn('left_out', answer)
        # Once a Task elsewhere holds the word itself, that is the answer, and no other spelling is offered.
        noted = self.create(self.beta, 'Format question')
        self.comment(noted, 'VASK is a file format.')
        answer = self.search('vask', scope='global')
        self.assertEqual([(entry['why'], entry['matches'], entry['with'], [place['id'] for place in entry['in']]) for entry in answer['left_out']],
                         [('in project Beta', 1, {'project_id': self.beta, 'scope': 'project'}, [noted['id']])])
        self.assertNotIn('near_spellings', answer)

    def test_a_search_that_finds_its_text_does_and_says_nothing_more(self):
        first = self.create(None, 'Verlo quote')
        self.create(None, 'Verlo invoice')
        self.comment(self.create(None, 'Weekly review'), 'Marlowe answered.')
        self.create(self.beta, 'Verlo contract')
        with mock.patch.object(TaskOperations, 'unfound', side_effect=AssertionError('extra work')):
            page = self.search('verlo', scope='global', limit=1)
            self.assertEqual(set(page), {'tasks', 'next_cursor'})
            self.assertEqual([task['id'] for task in self.search('verlo', scope='global', limit=1, cursor=page['next_cursor'])['tasks']], [first['id']])
            for arguments in ({'text': 'marlowe'}, {'text': first['id']}, {'text': '', 'snooze_filter': 'snoozed'}):
                self.search(arguments.pop('text'), scope='global', **arguments)

    def test_the_agent_is_sent_both_fields_whole(self):
        self.create(self.beta, 'Verlo contract', parent_id=self.create(self.beta, 'Brennik')['id'])
        for text, field in (('verlo', 'left_out'), ('Brenik', 'near_spellings')):
            answer = self.search(text, scope='global', parent_id=None)
            sent = present('tasks_list', {'status': 'ok', 'data': answer})['data']
            self.assertEqual(sent, {field: answer[field]})


if __name__ == '__main__':
    unittest.main()
