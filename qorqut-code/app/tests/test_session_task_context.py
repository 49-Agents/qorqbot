"""What a session is told of its Tasks when it opens and when it is reopened, over the real Task engine and timelines."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from uuid import uuid4

from qorqut_operations.policy.resolver import AgentPolicyBasis, PolicyResolver

from qorqut.agents.resolver import AgentConfigResolver
from qorqut.composition.policy import HOST_POLICY_RULES
from qorqut.domains.timeline import Timeline
from qorqut.instance_paths import InstancePaths
from qorqut.sessions import folder, task_context

from test_single_source import Fixture, STAMP, profile


class TaskContextTests(Fixture):
    def setUp(self):
        super().setUp()
        Timeline(NS(application=self.app, registry=self.registry)).register()
        self.project, self.other, self.session = str(uuid4()), str(uuid4()), str(uuid4())
        with self.db.transaction() as uow:
            for identity, name, slug in ((self.project, 'Shop', 'shop'), (self.other, 'Blog', 'blog')):
                uow.repository('projects').insert({'id': identity, 'name': name, 'slug': slug, 'workspace': slug})
            uow.repository('principals').insert(dict(id=self.session, kind='agent', display_name='Session', active=1,
                                                     created_at=STAMP, updated_at=STAMP))
            uow.connection.execute('INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,created_at,'
                                   'updated_at) VALUES(?,?,?,?,?,?,?)',
                                   (self.session, self.session, 'session', '/session', profile('session'), STAMP, STAMP))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.paths = InstancePaths(Path(directory.name).resolve() / 'instance', {})
        self.clock = '2026-11-12T08:00:00.000000Z'
        patcher = patch('qorqut.domains.timeline.timestamp', lambda: self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sessions = NS(app=self.app, runtime=NS(application=self.app), paths=self.paths, now=lambda: self.clock)
        self.reach = frozenset({self.project, self.other})

    def ctx(self, who):
        return replace(super().ctx(who), allowed_project_ids=self.reach)

    # ----- fixtures -----------------------------------------------------------------------------------------------------

    def made(self, title, project=None, **values):
        lead = replace(self.ctx(self.lead), project_id=project)
        return self.ok(self.app.invoke(lead, 'tasks_create', {'title': title, **({} if project else {'scope': 'global'}), **values},
                                       {'idempotency_key': str(uuid4())}))['task']['id']

    def at(self, stamp, kind, item_id, text=None, *, remove=None, project=None, type='task'):
        self.clock = stamp
        item = {'type': type, 'id': item_id, 'project_id': item_id if type == 'project' else project}
        change = {'action': 'remove', 'entry_id': remove} if remove else {'action': 'add', 'kind': kind, 'text': text}
        self.ok(self.app.invoke(self.ctx(self.lead), 'timeline_file', {'scope': 'global', 'item': item, 'changes': [change]},
                                {'idempotency_key': str(uuid4())}))
        with self.db.read() as uow:
            return uow.connection.execute('SELECT id FROM timeline_entries ORDER BY sequence DESC LIMIT 1').fetchone()[0]

    def row(self, *task_ids, created='2026-11-14T00:00:00.000000Z'):
        row = {'id': self.session, 'task_ids_json': json.dumps(list(task_ids)), 'schedule_id': None, 'created_at': created,
               'turn_seen_at': None}
        folder.real(self.paths, row).mkdir(parents=True, exist_ok=True)
        return row

    def read(self, row, *, reopened=False, at=None):
        if at:
            self.clock = at
        told = task_context.read(self.sessions, row, reopened=reopened)
        task_context.remember(self.paths, row, told)
        return told.text

    # ----- tests --------------------------------------------------------------------------------------------------------

    def test_no_tasks_say_nothing(self):
        self.assertEqual(self.read(self.row()), '')

    def test_the_opening_holds_the_task_its_parents_and_projects_decisions_and_marks_what_is_newer(self):
        parent = self.made('Campaign', self.project)
        task = self.made('Send the letter', self.project, parent_id=parent)
        self.at('2026-11-12T09:00:00.000000Z', 'decision', self.project, 'Plain text only.', type='project')
        self.at('2026-11-12T09:01:00.000000Z', 'fact', self.project, 'The shop opened in May.', type='project')
        self.at('2026-11-12T09:02:00.000000Z', 'decision', parent, 'One wave per week.', project=self.project)
        self.at('2026-11-12T09:03:00.000000Z', 'goal', task, 'Reach old customers.', project=self.project)
        gone = self.at('2026-11-12T09:04:00.000000Z', 'decision', task, 'Send on Fridays.', project=self.project)
        self.at('2026-11-12T09:05:00.000000Z', None, task, remove=gone, project=self.project)
        self.at('2026-11-15T09:00:00.000000Z', 'decision', task, 'Do not send before review.', project=self.project)
        self.at('2026-11-12T09:06:00.000000Z', 'fact', task, 'The list has 40 names.', project=self.project)
        self.assertEqual(self.read(self.row(task)), '\n'.join([
            'What holds on your Tasks:',
            'Project "Shop":', 'Decisions:', '- Plain text only. (12 Nov)',
            'Parent Task "Campaign":', 'Decisions:', '- One wave per week. (12 Nov)',
            f'Task {task} "Send the letter":', 'Goal: Reach old customers. (12 Nov)',
            'Decisions:', '- Do not send before review. (15 Nov, newer than your brief)',
            'Facts:', '- The list has 40 names. (12 Nov)',
            task_context.RULE]))

    def test_a_closed_task_is_named_as_closed_and_one_out_of_reach_only_by_its_id(self):
        done = self.made('Old launch')
        hidden = self.made('Blog plan', self.other)
        self.at('2026-11-12T09:00:00.000000Z', 'decision', hidden, 'Keep it short.', project=self.other)
        self.at('2026-11-12T09:01:00.000000Z', 'decision', self.other, 'Blog rule.', type='project')
        self.ok(self.invoke(self.lead, 'tasks_update', {'task_id': done, 'changes': {'status': 'done'}}))
        self.reach = frozenset({self.project})
        self.assertEqual(self.read(self.row(done, hidden, 'zz99zz')), '\n'.join([
            'Your Tasks:', f'Task {done} "Old launch" (closed: done)', f'Task {hidden}: you cannot read it.',
            'Task zz99zz: you cannot read it.']))

    def test_a_reopening_tells_only_what_changed_since_it_was_last_told(self):
        task = self.made('Weekly report')
        old = self.at('2026-11-12T09:00:00.000000Z', 'decision', task, 'Send it on Monday.')
        self.at('2026-11-12T09:01:00.000000Z', 'fact', task, 'Two readers.')
        row = self.row(task)
        self.read(row, at='2026-11-15T00:00:00.000000Z')
        self.assertEqual(self.read(row, reopened=True, at='2026-11-16T00:00:00.000000Z'), '')
        self.at('2026-11-17T09:00:00.000000Z', None, task, remove=old)
        self.at('2026-11-17T09:01:00.000000Z', 'decision', task, 'Send it on Tuesday.')
        self.assertEqual(self.read(row, reopened=True, at='2026-11-18T00:00:00.000000Z'), '\n'.join([
            'Changes on your Tasks since 16 Nov:', f'Task {task} "Weekly report":',
            '- New decision: Send it on Tuesday. (17 Nov)', '- No longer holds (decision of 12 Nov): Send it on Monday.',
            task_context.RULE]))
        self.assertEqual(self.read(row, reopened=True, at='2026-11-19T00:00:00.000000Z'), '')

    def test_a_moved_task_is_found_and_its_new_projects_decisions_are_told_at_the_reopening(self):
        task = self.made('Landing page', self.project)
        self.at('2026-11-12T09:00:00.000000Z', 'decision', self.other, 'No prices on pages.', type='project')
        row = self.row(task)
        self.read(row, at='2026-11-15T00:00:00.000000Z')
        with self.db.transaction() as uow, uow.relocating(self.project, self.other, [task]):     # as a move writes it
            uow.connection.execute('UPDATE tasks SET project_id=? WHERE id=?', (self.other, task))
        self.assertEqual(self.read(row, reopened=True, at='2026-11-16T00:00:00.000000Z'), '\n'.join([
            'Changes on your Tasks since 15 Nov:', 'Project "Blog":', 'Decisions:', '- No prices on pages. (12 Nov)',
            task_context.RULE]))

    def test_the_hosts_own_context_for_the_session_reads_its_tasks(self):
        """The other tests hand in a context; this one has the host build it for the session, as at a real opening."""
        task = self.made('Landing page', self.project)
        self.at('2026-11-12T09:00:00.000000Z', 'decision', self.project, 'No prices on pages.', type='project')
        current = NS(revision=1, scope=NS(global_capabilities=['read_global_context']), role=None, data={'plugins': []})
        host = NS(paths=self.paths, profile=lambda principal, connection=None: (current, {}))
        authority = NS(refresh_invocation_context=lambda ctx, uow: AgentConfigResolver.refresh_invocation_context(host, ctx, uow),
                       policy_basis=lambda ctx, uow: AgentPolicyBasis(defaults={'tasks_get': 'allow'}, overrides={},
                                                                      role={'id': 'session'}, revision=1),
                       operation_available=lambda *a: True, plugin_declares=lambda *a: False)
        self.app.policy = PolicyResolver(self.registry, agent_resolver=authority, rules=HOST_POLICY_RULES)
        self.app.context_resolver = self.app.policy.refresh_context
        with patch.object(task_context, '_readable', wraps=task_context._readable) as checked:
            text = task_context.read(self.sessions, self.row(task)).text
        self.assertIn('- No prices on pages. (12 Nov)', text)
        self.assertIn(f'Task {task} "Landing page"', text)
        self.assertEqual(checked.call_count, 2)          # the Task and its Project, each by the session's own read


del Fixture

if __name__ == '__main__':
    unittest.main()
