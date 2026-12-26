"""Timeline delivery: a Task read carries the state of the Project, each parent Task and the Task, once per conversation.
Global has no timeline: nothing of it is sent, whatever an earlier filing left in the store."""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, PropertyMock, patch
from uuid import uuid4

from mcp import types
from qorqut_operations.application.batches import descriptor as batch_descriptor
from qorqut_operations.application.plans import UUID, schema
from qorqut_operations.contracts import OperationResult, Principal, plain
from qorqut.agents.resolver import AgentConfigResolver as AgentResolver
from qorqut.composition import public_ids as host_public_ids
from qorqut_operations.timeline import filing, state as timeline_state
from qorqut.domains.timeline import Timeline
from qorqut.domains.timeline_delivery import TimelineDelivery
from qorqut.transport import batches, mcp, mcp_outcomes, mcp_presentation

from test_single_source import Fixture

DAY = '2026-11-13T10:00:00.000000Z'
GLOBAL = {'type': 'global', 'id': 'global', 'project_id': None}
OLD = 'Reply to the owner in plain words.'
FIRST, SECOND = str(uuid4()), str(uuid4())


class Headers:
    def __init__(self, **values):
        self.values = values

    def getlist(self, name):
        return [self.values[name]] if name in self.values else []

    def get(self, name, default=None):
        return self.values.get(name, default)


class Caller(mcp.RegisteredAgentCaller):
    """The agent route's caller with its gates open: these tests are about what the read carries."""

    def __init__(self, ctx):
        self.ctx = ctx

    exposes = lambda self, descriptor: True
    check_operation = validate_options = validate_arguments = lambda self, *a: None
    invocation_context = lambda self, actor, **values: self.ctx


class DeliveryTests(Fixture):
    def setUp(self):
        super().setUp()
        Timeline(NS(application=self.app, registry=self.registry)).register()
        self.delivery = TimelineDelivery(NS(database=self.db))
        self.registry.register(batch_descriptor())
        self.project = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('projects').insert({'id': self.project, 'name': 'Example project', 'slug': 'example',
                                                 'workspace': 'example'})
        self.clock = ['2026-11-13T14:02:00.000000Z']
        for target, value in (('qorqut.domains.timeline.timestamp', lambda: DAY),
                              ('qorqut.domains.timeline_delivery.timestamp', lambda: self.clock[0])):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.headers, self.meta = Headers(), {}
        self.transport = mcp.MCPTransport(NS(application=self.app, registry=self.registry, timeline_delivery=self.delivery,
                                             database=self.db, require_authority=lambda: None), None, None,
                                          caller=Caller(self.ctx(self.worker)))
        patcher = patch.object(type(self.transport.server), 'request_context', new_callable=PropertyMock,
                               return_value=NS(request=NS(headers=self.headers, scope={}), meta=self.meta))
        patcher.start()
        self.addCleanup(patcher.stop)

    def ctx(self, who):
        return replace(super().ctx(who), allowed_project_ids=frozenset({self.project}))

    def conversation(self, session=FIRST):
        self.headers.values = {'x-qorqut-native-session': session} if session else {}

    def file(self, item, kind, text):
        return self.ok(self.app.invoke(self.ctx(self.lead), 'timeline_file', {
            'scope': 'global', 'item': item, 'changes': [{'action': 'add', 'kind': kind, 'text': text}]},
            {'idempotency_key': str(uuid4())}))

    def old_global(self, text=OLD):
        """A row filed on Global before it lost its timeline, written as the store layer still accepts it."""
        with self.db.transaction() as uow:
            filing.write(uow.connection, GLOBAL, [{'action': 'add', 'kind': 'decision', 'text': text}], [], created_by=self.lead, at=DAY)

    def item(self, task):
        return {'type': 'task', 'id': task['id'], 'project_id': None}

    def tasks_get(self, task_id, **more):
        """The agent route's tasks_get call as the model receives it (the result data)."""
        value = asyncio.run(self.transport._single_result_timed(
            'tasks_get', {'scope': 'global', 'task_id': task_id, **more}, NS(principal=Principal(self.worker, 'agent')), 'request', {}))
        return plain(value)

    def reread(self, task_id, token='', **more):
        """A tasks_get with ``if_read_token``: the whole result, whose ``read_state`` carries the token to echo next time."""
        value = asyncio.run(self.transport._single_result_timed(
            'tasks_get', {'scope': 'global', 'task_id': task_id, 'if_read_token': token, **more},
            NS(principal=Principal(self.worker, 'agent'), credential_id='credential', registration_id='registration'),
            'request', {}))
        return plain(value)

    def chain(self, task_id, **more):
        value = self.tasks_get(task_id)
        self.assertEqual(value['status'], 'ok', value)
        return value['data'].get('timeline')

    def rows(self, sql, *values):
        with self.db.read() as uow:
            return [tuple(row) for row in uow.connection.execute(sql, values).fetchall()]

    def recorded(self):
        return self.rows('SELECT conversation_id, item_type, project_id, revision FROM timeline_deliveries ORDER BY item_type, item_id')

    # -- what a Task read carries ---------------------------------------------------------------------------------

    def short(self, task_id):
        return self.tasks_get(task_id, timeline_detail='omit')['data']

    def test_a_status_read_carries_the_tasks_own_entries_and_names_what_it_left_out(self):
        parent = self.task(self.lead, 'Pay creators')
        child = self.task(self.lead, 'Pay October creators', parent_id=parent['id'])
        self.conversation()
        # Nothing was ever filed: nothing is said.
        self.assertEqual({'timeline', 'timeline_omitted'} & set(self.short(child['id'])), set())
        self.file(self.item(parent), 'decision', 'One provider only.')
        entry = self.file(self.item(child), 'fact', 'The hold was cleared.')['filed']['entries'][0]
        data = self.short(child['id'])
        self.assertIn('The hold was cleared.', data['timeline'])
        self.assertNotIn('One provider only.', str(data))
        self.assertEqual(data['timeline_omitted'], {'unseen': ['Task "Pay creators"'], 'read_with': 'tasks_get timeline_detail=normal'})
        self.assertEqual(self.short(child['id'])['timeline'],
                         'Task "Pay October creators": unchanged since 14:02; timeline_get reads it again')
        # The short reads recorded the Task's own level only, so the full read still shows the parent.
        full = self.chain(child['id']).split('\n\n')
        self.assertIn('One provider only.', full[0])
        self.assertIn('unchanged since', full[1])
        self.assertEqual(self.short(child['id'])['timeline_omitted'],
                         {'unchanged': ['Task "Pay creators"'], 'read_with': 'tasks_get timeline_detail=normal'})
        self.ok(self.app.invoke(self.ctx(self.lead), 'timeline_file', {'scope': 'global', 'item': self.item(child),
                'changes': [{'action': 'remove', 'entry_id': entry}]}, {'idempotency_key': str(uuid4())}))
        self.assertIn('Task "Pay October creators" — nothing holds now', self.short(child['id'])['timeline'])

    def test_receipts_batch_does_not_deliver_task_timeline(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'decision', 'The owner set the payment day.')
        self.conversation()
        self.registry.add_retired_name('old_tasks_get', 'tasks_get')
        actor = NS(principal=Principal(self.worker, 'agent'))

        async def authorize():
            return actor

        async def invoke(name, arguments, actor, **kwargs):
            return await self.transport._single_result(name, arguments, actor, **kwargs)

        for name, detail in [('old_tasks_get', {}), ('tasks_get', {'timeline_detail': 'omit'})]:
            arguments = {'result_detail': 'receipts', 'operations': [
                {'id': 'task', 'operation': name, 'arguments': {'scope': 'global', 'task_id': task['id'], **detail}}]}
            batches.validate_entries(arguments, self.registry)
            result = asyncio.run(batches.execute(arguments, invoke=invoke, authorize=authorize, registry=self.registry))
            receipt = mcp_outcomes.batch_receipts(mcp_presentation.finalize(result))
            self.assertEqual(receipt['data']['results'][0]['timeline_omitted'], mcp.TASK_TIMELINE_UNSEEN)
            self.assertIn('normal tasks_get or timeline_get', receipt['result_cut']['note'])
            self.assertEqual(self.recorded(), [])
        self.assertIn('The owner set the payment day.', self.chain(task['id']))
        self.assertEqual(len(self.recorded()), 1)

    def test_task_timeline_option_does_not_allow_unknown_values_or_other_operations(self):
        task = self.task(self.lead, 'Pay creators')
        self.conversation()
        self.assertEqual(self.tasks_get(task['id'], timeline_detail='nope')['status'], 'error')
        self.assertEqual(self.recorded(), [])
        with self.assertRaises(mcp.DomainError):
            mcp.split_task_timeline('tasks_list', {'timeline_detail': 'omit'})

    def test_status_only_and_normal_tokens_are_not_interchangeable(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The owner cleared the hold.')
        self.conversation()
        short = self.reread(task['id'], timeline_detail='omit')
        self.assertIn('The owner cleared the hold.', short['data']['timeline'])
        token = short['read_state']['token']
        # The other view is another read, and the same view stays short until the Task's own level changes.
        self.assertFalse(self.reread(task['id'], token=token)['read_state']['unchanged'])
        self.assertEqual(self.reread(task['id'], token, timeline_detail='omit')['data'], {'not_modified': True})
        self.file(self.item(task), 'fact', 'The payment went out.')
        again = self.reread(task['id'], token, timeline_detail='omit')['data']
        self.assertTrue(again['not_modified'])
        self.assertIn('The payment went out.', again['timeline'])

    def test_a_status_read_in_an_unknown_conversation_carries_the_tasks_entries_every_time(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The owner cleared the hold.')
        self.conversation(None)
        for _ in range(2):
            self.assertIn('The owner cleared the hold.', self.short(task['id'])['timeline'])
        self.assertEqual(self.recorded(), [])

    def test_status_only_failed_read_has_no_omission_receipt_or_delivery(self):
        self.conversation()
        result = self.tasks_get('no-such-task', timeline_detail='omit')
        self.assertEqual(result['status'], 'error')
        self.assertNotIn('timeline_omitted', result.get('data', {}))
        self.assertEqual(self.recorded(), [])

    def test_task_tool_schema_exposes_status_only_and_default_behavior(self):
        schema = mcp.tool_schema(self.registry, 'tasks_get')
        option = schema['properties']['timeline_detail']
        self.assertEqual(option['enum'], ['normal', 'omit'])
        self.assertEqual(option['default'], 'normal')
        self.assertIn('timeline_detail=omit', mcp_presentation.description('tasks_get'))
        for name in ('tasks_list', *sorted(mcp_presentation.TASK_WRITES)):
            self.assertNotIn('timeline_detail', mcp_presentation.description(name), name)
            self.assertNotIn('timeline_detail', mcp.tool_schema(self.registry, name)['properties'], name)

    def test_a_task_read_carries_the_chain_and_the_second_read_shows_unchanged_lines(self):
        parent = self.task(self.lead, 'Pay creators')
        child = self.task(self.lead, 'Pay October creators', parent_id=parent['id'])
        self.file(self.item(parent), 'fact', 'The hold on creator R. was cleared.')
        self.file(self.item(child), 'progress', '9 of 14 paid.')
        self.conversation()
        first = self.chain(child['id'])
        self.assertEqual(first.split('\n\n'), [
            'Task "Pay creators" — what holds now (revision 1)\nFacts:\n- [%s] The hold on creator R. was cleared. (13 Nov)\n'
            'Further reading: 1 subtask (timeline_get with history)' % self.entry(self.item(parent)),
            'Task "Pay October creators" — what holds now (revision 2)\nProgress: 9 of 14 paid. (13 Nov)'])
        self.assertEqual(len(self.recorded()), 2)
        self.assertEqual(self.chain(child['id']).split('\n\n'), [
            'Task "Pay creators": unchanged since 14:02; timeline_get reads it again',
            'Task "Pay October creators": unchanged since 14:02; timeline_get reads it again'])

    def entry(self, item):
        """The public id of the item's one entry: the delivered text names the entry the agent reads by that id."""
        internal = self.rows('SELECT id FROM timeline_entries WHERE item_type=? AND item_id=?', item['type'], item['id'])[0][0]
        return host_public_ids.names(self.db, [('timeline', internal)])[internal]

    def test_a_level_without_entries_or_questions_is_its_title_only_and_needs_no_record(self):
        task = self.task(self.lead, 'Plain work')
        self.conversation()
        self.assertEqual(self.chain(task['id']), 'Task "Plain work"')
        self.assertEqual(self.recorded(), [])

    def test_a_level_that_changed_since_is_sent_again_in_full(self):
        parent = self.task(self.lead, 'Pay creators')
        child = self.task(self.lead, 'Pay October creators', parent_id=parent['id'])
        self.file(self.item(parent), 'decision', 'One provider only.')
        self.conversation()
        self.chain(child['id'])
        self.clock[0] = '2026-11-13T15:30:00.000000Z'
        self.file(self.item(parent), 'decision', 'Pay on the 20th.')
        again = self.chain(child['id']).split('\n\n')
        self.assertEqual(len(again), 2)
        self.assertIn('Pay on the 20th.', again[0])
        self.assertIn('One provider only.', again[0])
        self.assertEqual(self.chain(child['id']).split('\n\n')[0],
                         'Task "Pay creators": unchanged since 15:30; timeline_get reads it again')

    def test_every_conversation_of_an_agent_is_sent_its_own_copy(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation(FIRST)
        self.chain(task['id'])
        self.conversation(SECOND)
        self.assertIn('what holds now', self.chain(task['id']))
        self.assertEqual({row[0] for row in self.recorded()}, {FIRST, SECOND})

    def test_an_item_whose_entries_were_all_removed_says_nothing_holds_now(self):
        task = self.task(self.lead, 'Pay creators')
        gone = self.file(self.item(task), 'fact', 'The hold stands.')['filed']['entries'][0]
        self.conversation()
        self.chain(task['id'])
        self.ok(self.app.invoke(self.ctx(self.lead), 'timeline_file', {'scope': 'global', 'item': self.item(task),
                'changes': [{'action': 'remove', 'entry_id': gone}]}, {'idempotency_key': str(uuid4())}))
        self.assertEqual(self.chain(task['id']), 'Task "Pay creators" — nothing holds now (revision 2)')

    def test_a_project_task_carries_the_project_level_then_each_parent_root_first_then_the_task(self):
        project = {'type': 'project', 'id': self.project, 'project_id': self.project}
        self.file(project, 'decision', 'Reusable cards for every shop.')
        levels = self.delivery.levels({'id': 'x', 'project_id': self.project, 'parent_id': None, 'title': 'Cards'}, self.read_uow())
        self.assertEqual([(item['type'], title) for item, title in levels], [('project', 'Example project'), ('task', 'Cards')])

        def inside(title, **extra):
            made = self.app.invoke(replace(self.ctx(self.lead), project_id=self.project), 'tasks_create', {'title': title, **extra},
                                   {'idempotency_key': str(uuid4())})
            return self.ok(made)['task']
        root = inside('Root')
        middle = inside('Middle', parent_id=root['id'])
        levels = self.delivery.levels({'id': 'x', 'project_id': self.project, 'parent_id': middle['id'], 'title': 'Leaf'}, self.read_uow())
        self.assertEqual([(item['type'], title) for item, title in levels],
                         [('project', 'Example project'), ('task', 'Root'), ('task', 'Middle'), ('task', 'Leaf')])

    def test_a_task_in_a_subproject_carries_every_project_level_root_first_each_once_per_conversation(self):
        marketing, seo = str(uuid4()), str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('projects').insert({'id': marketing, 'name': 'Marketing', 'slug': 'marketing', 'workspace': 'm',
                                                 'parent_id': self.project, 'folder': 'example/subprojects/marketing'})
            uow.repository('projects').insert({'id': seo, 'name': 'SEO', 'slug': 'seo', 'workspace': 's', 'parent_id': marketing,
                                                 'folder': 'example/subprojects/marketing/subprojects/seo'})
        lead = replace(self.ctx(self.lead), allowed_project_ids=frozenset({self.project, marketing, seo}))
        for project, text in ((self.project, 'One brand across every shop.'), (marketing, 'Organic first.'), (seo, 'Target long-tail queries.')):
            self.ok(self.app.invoke(lead, 'timeline_file', {'scope': 'global', 'item': {'type': 'project', 'id': project, 'project_id': project},
                    'changes': [{'action': 'add', 'kind': 'decision', 'text': text}]}, {'idempotency_key': str(uuid4())}))
        task = {'id': 'audit', 'project_id': seo, 'parent_id': None, 'title': 'Audit the blog'}
        levels = self.delivery.levels(task, self.read_uow())
        self.assertEqual([(item, title) for item, title in levels], [
            ({'type': 'project', 'id': self.project, 'project_id': self.project}, 'Example project'),
            ({'type': 'project', 'id': marketing, 'project_id': marketing}, 'Marketing'),
            ({'type': 'project', 'id': seo, 'project_id': seo}, 'SEO'),
            ({'type': 'task', 'id': 'audit', 'project_id': seo}, 'Audit the blog')])
        sent = self.delivery.chain(self.worker, FIRST, task).split('\n\n')
        for line, text in zip(sent, ('One brand across every shop.', 'Organic first.', 'Target long-tail queries.')):
            self.assertIn(text, line)
        # A sibling Task in Marketing, read later in the same conversation: the levels already held are one line each.
        sibling = {'id': 'ads', 'project_id': marketing, 'parent_id': None, 'title': 'Plan ads'}
        self.assertEqual(self.delivery.chain(self.worker, FIRST, sibling).split('\n\n')[:2], [
            'Project "Example project": unchanged since 14:02; timeline_get reads it again',
            'Project "Marketing": unchanged since 14:02; timeline_get reads it again'])
        # Only the level that changed is sent again in full.
        self.ok(self.app.invoke(lead, 'timeline_file', {'scope': 'global', 'item': {'type': 'project', 'id': marketing, 'project_id': marketing},
                'changes': [{'action': 'add', 'kind': 'fact', 'text': 'Budget is set monthly.'}]}, {'idempotency_key': str(uuid4())}))
        again = self.delivery.chain(self.worker, FIRST, task).split('\n\n')
        self.assertIn('unchanged since', again[0])
        self.assertIn('Budget is set monthly.', again[1])
        self.assertIn('unchanged since', again[2])

    def test_a_global_task_carries_each_parent_root_first_then_the_task_and_no_project_level(self):
        root = self.task(self.lead, 'Root')
        middle = self.task(self.lead, 'Middle', parent_id=root['id'])
        task = {'id': 'x', 'project_id': None, 'parent_id': middle['id'], 'title': 'Leaf'}
        levels = self.delivery.levels(task, self.read_uow())
        self.assertEqual([(item['type'], title) for item, title in levels], [('task', 'Root'), ('task', 'Middle'), ('task', 'Leaf')])
        self.assertEqual([item['project_id'] for item, title in levels], [None, None, None])
        alone = self.delivery.levels({'id': 'y', 'project_id': None, 'parent_id': None, 'title': 'Alone'}, self.read_uow())
        self.assertEqual([(item['type'], title) for item, title in alone], [('task', 'Alone')])

    def read_uow(self):
        manager = self.db.read()
        self.addCleanup(manager.__exit__, None, None, None)
        return manager.__enter__()

    # -- who is talking --------------------------------------------------------------------------------------------

    def test_an_unknown_conversation_gets_everything_and_nothing_is_recorded(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation(None)
        for _ in range(2):
            self.assertIn('what holds now', self.chain(task['id']))
        self.assertEqual(self.recorded(), [])
        self.headers.values = {'x-qorqut-native-session': 'not-a-session'}
        self.assertIn('what holds now', self.chain(task['id']))
        self.assertEqual(self.recorded(), [])

    def test_the_conversation_is_the_bridge_session_or_the_codex_thread_and_never_refused(self):
        self.assertEqual(mcp.conversation_id(Headers(**{'x-qorqut-native-session': FIRST}), {}), FIRST)
        self.assertEqual(mcp.conversation_id(Headers(), {'threadId': SECOND}), SECOND)
        self.assertEqual(mcp.conversation_id(Headers(**{'x-qorqut-native-session': FIRST}), NS(model_dump=lambda: {'threadId': SECOND})), FIRST)
        self.assertIsNone(mcp.conversation_id(Headers(), {}))
        self.assertIsNone(mcp.conversation_id(Headers(**{'x-qorqut-native-session': 'x'}), {'threadId': 5}))

    def test_a_codex_thread_is_the_conversation_when_the_bridge_names_none(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation(None)
        self.meta['threadId'] = SECOND
        self.chain(task['id'])
        self.assertEqual({row[0] for row in self.recorded()}, {SECOND})

    def test_a_failed_read_records_nothing_and_other_reads_of_a_task_stay_unchanged(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation()
        self.assertEqual(self.tasks_get('no-such-task')['status'], 'error')
        self.assertEqual(self.recorded(), [])
        # The ordinary read, as the dashboard and internal callers make it, has no chain.
        self.assertNotIn('timeline', self.ok(self.invoke(self.lead, 'tasks_get', {'task_id': task['id']})))

    # -- reset ------------------------------------------------------------------------------------------------------

    def test_a_new_context_resets_the_record_and_a_resume_or_prompt_keeps_it(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation()
        for event, last, resets in (('startup', 'c', True), ('clear', 'c', True), ('compact', 'c', True), ('fork', 'c', True),
                                    ('prompt', None, False), ('resume', 'c', False), ('prompt', 'c', False)):
            with self.subTest(event=event, last=last):
                self.chain(task['id'])
                self.assertEqual(len(self.recorded()), 1)
                self.delivery.start(self.worker, FIRST, event, last)
                self.assertEqual(len(self.recorded()), 0 if resets else 1)
                self.assertEqual('what holds now' in self.chain(task['id']), resets or not self.recorded())
                self.delivery.reset(self.worker, FIRST)

    def test_a_reset_leaves_other_conversations_and_agents_alone(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation(FIRST)
        self.chain(task['id'])
        self.conversation(SECOND)
        self.chain(task['id'])
        self.delivery.start(self.worker, FIRST, 'compact', 'c')
        self.delivery.start(self.lead, SECOND, 'compact', 'c')
        self.assertEqual({row[0] for row in self.recorded()}, {SECOND})

    # -- Global has no timeline -------------------------------------------------------------------------------------

    def test_an_old_global_row_is_not_sent_in_a_chain_and_is_never_recorded(self):
        self.old_global()
        task = self.task(self.lead, 'Pay creators')
        self.conversation()
        self.assertEqual(self.chain(task['id']), 'Task "Pay creators"')
        self.assertEqual(self.recorded(), [])
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        text = self.chain(task['id'])
        self.assertNotIn(OLD, text)
        self.assertNotIn('Global', text)
        self.assertEqual({row[1] for row in self.recorded()}, {'task'})
        self.assertFalse(hasattr(TimelineDelivery, 'compose') or hasattr(TimelineDelivery, 'brief'))
        self.assertEqual(self.rows('SELECT COUNT(*) FROM timeline_entries WHERE item_type=?', 'global'), [(1,)])

    def test_an_old_global_row_is_not_in_the_start_up_briefing(self):
        self.old_global()
        self.conversation()
        for event, last in (('startup', None), ('resume', 'config-1'), ('compact', 'config-1')):
            with self.subTest(event=event):
                result = self.bootstrap(event, last)
                self.assertEqual(result['work_briefing']['rendered'], 'Briefing.')
        self.assertEqual(self.recorded(), [])

    # -- the start hook's report ------------------------------------------------------------------------------------

    def bootstrap(self, event, last='config-1', session=FIRST):
        """``AgentResolver.bootstrap`` for a ready agent, with the configuration and the briefing stood in."""
        data = {'preparation': {'ready': True, 'runtimes': {'codex': {'ready': True}}}, 'context_refresh_required': False, 'tools': [],
                'agentic_catalog_revision': 'r', 'mandatory_context': {'rendered': 'Mandatory.'}}
        config = NS(effective_config_id='config-1', to_dict=lambda: data)
        resolver = NS(resolve_agent_config=lambda *a, **k: config, briefing=lambda *a: {'rendered': 'Briefing.'},
                      timeline_delivery=self.delivery, database=self.db)
        with patch('qorqut.bootstrap.skill_refresh.refresh', return_value=False):
            return AgentResolver._bootstrap(resolver, Principal(self.worker, 'agent'), registration_id='reg', session_id=session,
                                            event=event, last_effective_config_id=last, runtime='codex')

    def test_the_start_hook_resets_on_a_new_context_and_adds_no_timeline_to_the_work_briefing(self):
        self.old_global()
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation()
        briefing = self.bootstrap('startup', None)['work_briefing']['rendered']
        self.assertEqual(briefing, 'Briefing.')
        self.assertIn('The hold was cleared.', self.chain(task['id']))
        for event, last, kept in (('prompt', 'config-1', True), ('resume', 'config-1', True), ('compact', 'config-1', False),
                                  ('fork', 'config-1', False), ('clear', 'config-1', False), ('prompt', None, True)):
            with self.subTest(event=event, last=last):
                self.chain(task['id'])
                result = self.bootstrap(event, last)
                # A resume sends its context again but keeps the record; the briefing never carries a timeline.
                self.assertEqual(len(self.recorded()), 1 if kept else 0, self.recorded())
                self.assertNotIn(OLD, result.get('work_briefing', {}).get('rendered', ''))
                self.delivery.reset(self.worker, FIRST)

    def test_a_refused_start_does_not_reset(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation()
        self.chain(task['id'])
        with patch('qorqut.bootstrap.skill_refresh.refresh', side_effect=OSError):
            data = {'preparation': {'ready': False, 'runtimes': {}, 'projection_drift': []}}
            resolver = NS(resolve_agent_config=lambda *a, **k: NS(effective_config_id='c', to_dict=lambda: data),
                          timeline_delivery=self.delivery)
            result = AgentResolver._bootstrap(resolver, Principal(self.worker, 'agent'), registration_id='reg', session_id=FIRST,
                                              event='compact', last_effective_config_id=None, runtime='codex')
        self.assertFalse(result['ready'])
        self.assertEqual(len(self.recorded()), 1)

    # -- a re-read with a read token -----------------------------------------------------------------------------------

    def test_a_not_modified_reread_carries_the_chain_only_when_a_level_changed_for_the_conversation(self):
        parent = self.task(self.lead, 'Pay creators')
        child = self.task(self.lead, 'Pay October creators', parent_id=parent['id'])
        self.file(self.item(parent), 'decision', 'One provider only.')
        self.file(self.item(child), 'progress', '9 of 14 paid.')
        self.conversation()
        first = self.reread(child['id'])
        token = first['read_state']['token']
        self.assertIn('what holds now', first['data']['timeline'])
        # Every level was sent and nothing changed: the short result stays short.
        second = self.reread(child['id'], token)
        self.assertEqual(second['data'], {'not_modified': True})
        # The Task is unchanged, but a decision filed on its parent since is told, the rest as one-line markers.
        self.clock[0] = '2026-11-13T15:30:00.000000Z'
        self.file(self.item(parent), 'decision', 'Pay on the 20th.')
        third = self.reread(child['id'], token)
        self.assertTrue(third['data']['not_modified'])
        lines = third['data']['timeline'].split('\n\n')
        self.assertEqual(len(lines), 2)
        self.assertIn('Pay on the 20th.', lines[0])
        self.assertTrue(lines[1].startswith('Task "Pay October creators": unchanged since 14:02'))
        # It was recorded, so the next re-read is short again.
        self.assertEqual(self.reread(child['id'], token)['data'], {'not_modified': True})

    def test_a_not_modified_reread_from_an_unknown_conversation_carries_the_full_chain(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation(None)
        token = self.reread(task['id'])['read_state']['token']
        again = self.reread(task['id'], token)
        self.assertTrue(again['data']['not_modified'])
        self.assertIn('The hold was cleared.', again['data']['timeline'])
        self.assertEqual(self.recorded(), [])

    def test_a_failed_record_still_sends_every_level_in_full(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation()
        with patch.object(TimelineDelivery, 'record', side_effect=RuntimeError('database is locked')), \
                self.assertLogs('qorqut.domains.timeline_delivery', 'ERROR'):
            self.assertIn('The hold was cleared.', self.chain(task['id']))
        self.assertEqual(self.recorded(), [])
        # Nothing was recorded, so the next read sends it in full again.
        self.assertIn('The hold was cleared.', self.chain(task['id']))

    def test_a_chain_that_cannot_be_built_is_dropped_and_the_read_still_succeeds(self):
        task = self.task(self.lead, 'Pay creators')
        self.conversation()
        with patch.object(TimelineDelivery, 'build', side_effect=RuntimeError('broken')), self.assertLogs('qorqut.transport.mcp', 'ERROR'):
            value = self.tasks_get(task['id'])
        self.assertEqual(value['status'], 'ok')
        self.assertNotIn('timeline', value['data'])

    def test_a_reset_drops_the_agents_rows_older_than_thirty_days(self):
        task = self.task(self.lead, 'Pay creators')
        self.file(self.item(task), 'fact', 'The hold was cleared.')
        self.conversation(SECOND)
        self.chain(task['id'])
        self.clock[0] = '2026-12-20T09:00:00.000000Z'
        self.conversation(FIRST)
        self.chain(task['id'])
        self.delivery.start(self.worker, FIRST, 'startup', None)
        self.assertEqual(self.recorded(), [])
        self.clock[0] = '2026-12-20T09:00:00.000000Z'
        self.chain(task['id'])
        self.clock[0] = '2026-12-25T09:00:00.000000Z'
        self.delivery.start(self.worker, SECOND, 'resume', 'c')
        self.assertEqual(len(self.recorded()), 1)

    def test_a_failing_start_does_not_fail_the_start_hook(self):
        with patch.object(TimelineDelivery, 'start', side_effect=RuntimeError('locked')), self.assertLogs('qorqut.agents.resolver', 'ERROR'):
            result = self.bootstrap('startup', None)
        self.assertTrue(result['ready'])
        self.assertEqual(result['work_briefing']['rendered'], 'Briefing.')

    # -- the three replays ------------------------------------------------------------------------------------------

    def test_replay_a_hold_cleared_by_the_owner_reaches_a_fresh_worker_on_a_sibling_task(self):
        payouts = self.task(self.lead, 'Pay creators for October')
        self.task(self.lead, 'Pay creator Mila', parent_id=payouts['id'])
        sibling = self.task(self.lead, 'Pay creator Oskar', parent_id=payouts['id'])
        self.file(self.item(payouts), 'fact', 'The payment hold on creator Mila was cleared by the owner on 3 May.')
        # A fresh conversation of the worker opens the sibling payments Task and is told.
        self.conversation(SECOND)
        self.assertIn('The payment hold on creator Mila was cleared by the owner on 3 May.', self.chain(sibling['id']))

    def test_replay_a_reusable_card_decision_filed_on_a_project_survives_a_compaction(self):
        project = {'type': 'project', 'id': self.project, 'project_id': self.project}
        self.file(project, 'decision', 'Shop cards are reusable across seasons.')
        task = {'id': 'cards', 'project_id': self.project, 'parent_id': None, 'title': 'Design cards'}
        sent = self.delivery.chain(self.worker, FIRST, task)
        self.assertIn('Shop cards are reusable across seasons.', sent)
        self.assertIn('Project "Example project": unchanged since 14:02', self.delivery.chain(self.worker, FIRST, task))
        # The conversation is compacted: its start hook reports it, and the next Task read sends the decision in full.
        self.delivery.start(self.worker, FIRST, 'compact', 'config-1')
        self.assertIn('Shop cards are reusable across seasons.', self.delivery.chain(self.worker, FIRST, task))

    def test_replay_an_email_cadence_decision_survives_a_failed_tool_call(self):
        task = self.task(self.lead, 'Send the weekly emails')
        self.file(self.item(task), 'decision', 'Send campaign emails every 20 minutes.')
        self.conversation()
        # The call fails before the model reads anything: nothing may count as delivered.
        failed = self.tasks_get('no-such-task')
        self.assertEqual(failed['status'], 'error')
        with patch.object(self.delivery, 'chain', side_effect=RuntimeError('lost in transit')), self.assertLogs(mcp.logger, 'ERROR'):
            self.assertNotIn('timeline', self.tasks_get(task['id'])['data'])
        self.assertEqual(self.recorded(), [])
        self.assertIn('Send campaign emails every 20 minutes.', self.chain(task['id']))


    # -- what the start text told ---------------------------------------------------------------------------------------

    def told(self, session=FIRST):
        """The conversation's start text held the goal and decisions of the Project as they are now."""
        self.conversation(session)
        with self.db.read() as uow:
            now = timeline_state.state(uow.connection, {'type': 'project', 'id': self.project, 'project_id': self.project})['revision']
        self.delivery.started(self.worker, session, {self.project: now})

    def test_the_first_read_sends_what_the_start_text_did_not_hold(self):
        self.project_filed()
        self.file({'type': 'project', 'id': self.project, 'project_id': self.project}, 'fact', 'The printer is in Harlow.')
        task = self.in_project('Plan the cards')
        self.told()
        first = self.call('tasks_get', {'task_id': task['id']})['data']['timeline'].split('\n\n')[0]
        self.assertIn('The printer is in Harlow.', first)
        self.assertIn('Goal and decisions: as your start text says', first)
        self.assertNotIn('Reusable cards for every shop.', first)
        self.assertIn('unchanged since', self.call('tasks_get', {'task_id': task['id']})['data']['timeline'])
        # Another conversation was told nothing.
        self.conversation(SECOND)
        self.assertIn('Reusable cards for every shop.', self.call('tasks_get', {'task_id': task['id']})['data']['timeline'])

    def test_a_decision_filed_or_removed_since_the_start_sends_the_whole_level(self):
        self.project_filed()
        task = self.in_project('Plan the cards')
        item = {'type': 'project', 'id': self.project, 'project_id': self.project}
        self.told()
        self.assertEqual(self.call('tasks_get', {'task_id': task['id']})['data']['timeline'].split('\n\n')[0],
                         'Project "Example project": as your start text says; timeline_get reads it again')
        self.assertNotIn('timeline', self.call('tasks_update', {'task_id': task['id'], 'changes': {'next_step': 'Draft it'}})['data'])
        self.project_filed('Cards are printed in blue.')
        whole = self.call('tasks_update', {'task_id': task['id'], 'changes': {'next_step': 'Print it'}})['data']['timeline']
        self.assertIn('Reusable cards for every shop.', whole)
        self.assertIn('Cards are printed in blue.', whole)
        self.told(SECOND)
        with self.db.transaction() as uow:
            gone = timeline_state.state(uow.connection, item)['decisions'][0]['id']
            filing.write(uow.connection, item, [{'action': 'remove', 'entry_id': gone}], [], created_by=self.lead, at=DAY)
        after = self.call('tasks_get', {'task_id': task['id']})['data']['timeline']
        self.assertIn('Cards are printed in blue.', after)
        self.assertNotIn('Reusable cards for every shop.', after)
        self.assertNotIn('start text', after)

    def test_what_the_start_told_outlives_the_startup_hook_but_no_later_new_context(self):
        self.project_filed()
        task = self.in_project('Plan the cards')
        for event, known in (('startup', True), ('resume', True), ('compact', False), ('clear', False)):
            with self.subTest(event=event):
                self.told()
                self.delivery.start(self.worker, FIRST, event, None)
                self.assertEqual('start text' in self.call('tasks_get', {'task_id': task['id']})['data']['timeline'], known)
                self.delivery.reset(self.worker, FIRST)

    # -- read only when the answer that goes out holds it --------------------------------------------------------------

    def send(self, name, arguments):
        """One tool call as the client makes it: the answer's text. What is delivered is recorded against it."""
        actor = NS(principal=Principal(self.worker, 'agent'), credential_id='credential', registration_id='registration')
        request = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
        with patch.object(self.transport, '_request_actor', return_value=actor), \
                patch.object(self.transport, '_authorize_batch', AsyncMock(return_value=actor)):
            answer = asyncio.run(self.transport.server.request_handlers[types.CallToolRequest](request)).root
        return answer.content[0].text

    def many_facts(self, item, count):
        """``count`` long facts on ``item``, written as the store layer takes them."""
        with self.db.transaction() as uow:
            for first in range(0, count, 10):
                filing.write(uow.connection, item, [{'action': 'add', 'kind': 'fact', 'text': f'Fact {number}. ' + 'x' * 380}
                                                    for number in range(first, min(first + 10, count))], [],
                             created_by=self.lead, at=DAY)

    @staticmethod
    def get(task, identity='a', **more):
        return {'id': identity, 'operation': 'tasks_get', 'arguments': {'scope': 'global', 'task_id': task['id'], **more}}

    def test_an_answer_cut_or_too_large_for_the_client_leaves_the_timeline_unread(self):
        long = self.task(self.lead, 'Long work')
        self.many_facts(self.item(long), 120)
        small = self.task(self.lead, 'Pay creators')
        self.file(self.item(small), 'fact', 'The hold was cleared.')
        self.conversation()
        self.assertIn('result_cut', json.loads(self.send('tasks_get', {'scope': 'global', 'task_id': long['id']})))
        self.assertEqual(self.recorded(), [])
        # A client keeps an answer above this size in a file.
        with patch.object(mcp_outcomes, 'LARGEST_ACCEPTED', 100):
            self.send('operations_batch', {'operations': [self.get(small)]})
        self.assertEqual(self.recorded(), [])
        self.assertIn('The hold was cleared.', self.send('tasks_get', {'scope': 'global', 'task_id': small['id'],
                                                                       'response_detail': 'text'}))
        self.assertEqual(len(self.recorded()), 1)

    def test_a_timeline_dropped_from_a_failed_batch_is_sent_again(self):
        task = self.task(self.lead, 'Long work')
        self.many_facts(self.item(task), 30)
        self.conversation()
        text = self.send('operations_batch', {'operations': [
            self.get(task), {'id': 'b', 'operation': 'tasks_get', 'arguments': {'scope': 'global', 'task_id': 'no-such-task'}}]})
        self.assertNotIn('Fact 29.', text)
        self.assertEqual(self.recorded(), [])
        self.assertIn('Fact 29.', self.send('tasks_get', {'scope': 'global', 'task_id': task['id']}))
        self.assertEqual(len(self.recorded()), 1)

    def test_a_level_two_reads_of_a_batch_share_is_sent_once_and_recorded(self):
        parent = self.task(self.lead, 'Pay creators')
        first, second = (self.task(self.lead, title, parent_id=parent['id']) for title in ('Pay Mila', 'Pay Oskar'))
        self.file(self.item(parent), 'decision', 'One provider only.')
        self.conversation()
        text = self.send('operations_batch', {'operations': [self.get(first), self.get(second, 'b')]})
        rows = json.loads(text)['data']['results']
        self.assertIn('One provider only.', rows[0]['result']['data']['timeline'])
        self.assertEqual(rows[1]['result']['data']['timeline'].split('\n\n')[0], 'Task "Pay creators": above in this answer')
        self.assertEqual(len(self.recorded()), 1)
        self.assertIn('unchanged since', self.send('tasks_get', {'scope': 'global', 'task_id': second['id']}))

    def test_a_receipt_batch_marks_a_task_only_while_it_holds_something_unseen(self):
        filed, plain_task = self.task(self.lead, 'Pay creators'), self.task(self.lead, 'Plain work')
        self.file(self.item(filed), 'fact', 'The hold was cleared.')
        self.conversation()

        def marks():
            text = self.send('operations_batch', {'result_detail': 'receipts',
                                                  'operations': [self.get(filed), self.get(plain_task, 'b')]})
            self.assertNotIn('The hold', text)
            return [row.get('timeline_omitted') for row in json.loads(text)['data']['results']]
        self.assertEqual(marks(), [mcp.TASK_TIMELINE_UNSEEN, None])
        self.assertEqual(self.recorded(), [])
        self.send('tasks_get', {'scope': 'global', 'task_id': filed['id']})
        self.assertEqual(marks(), [None, None])

    def test_the_chain_that_rides_with_a_write_counts_as_read_from_the_answer_that_goes_out(self):
        parent = self.task(self.lead, 'Pay creators')
        child = self.task(self.lead, 'Pay Mila', parent_id=parent['id'])
        self.file(self.item(parent), 'decision', 'One provider only.')
        self.conversation()
        text = self.send('tasks_update', {'scope': 'global', 'task_id': child['id'], 'changes': {'title': 'Pay Mila today'},
                                          'idempotency_key': str(uuid4())})
        self.assertIn('One provider only.', json.loads(text)['data']['timeline'])
        self.assertEqual(len(self.recorded()), 1)

    # -- the same chain rides with a write ----------------------------------------------------------------------------

    def project_filed(self, text='Reusable cards for every shop.'):
        self.file({'type': 'project', 'id': self.project, 'project_id': self.project}, 'decision', text)

    def call(self, name, arguments, *, project=True, who=None):
        """An agent write as the model receives it (the result), run in the Project or, with ``project=False``, in Global."""
        context = self.ctx(self.worker)
        if project:
            context = replace(context, project_id=self.project, review_project_id=self.project)
        self.transport.caller.ctx = context
        value = asyncio.run(self.transport._single_result_timed(
            name, {**arguments, 'idempotency_key': str(uuid4())}, NS(principal=Principal(who or self.worker, 'agent')), 'request', {}))
        value = plain(value)
        self.assertEqual(value['status'], 'ok', value)
        return value

    def in_project(self, title, **extra):
        made = self.app.invoke(replace(self.ctx(self.lead), project_id=self.project), 'tasks_create', {'title': title, **extra},
                               {'idempotency_key': str(uuid4())})
        return self.ok(made)['task']

    def stub_card(self):
        """The card tool is not part of this fixture's engine: stand it in with a result shaped like its own."""
        base = self.registry.get('tasks_create')
        source = schema({'type': {'enum': ['task', 'table', 'project', 'reference']}, 'id': {'type': 'string'},
                         'project_id': {'anyOf': [UUID, {'type': 'null'}]}}, ('type', 'id'))
        self.registry.register(replace(base, name='signoffs_input_create', normalize_arguments=None, prepare=lambda *a: None, apply=lambda *a: None,
            input_schema=schema({'scope': {'enum': ['global', 'project']}, 'request_key': {'type': 'string'},
                                 'form': {'type': 'object'}, 'source': source}, ('request_key', 'form'))))
        real = self.app.invoke
        card = lambda *a, **k: OperationResult.ok({'signoff': {'id': str(uuid4()), 'title': 'Question', 'state': 'pending',
                                                                'review_scope': {}}}, request_id='r')
        patcher = patch.object(self.app, 'invoke', lambda context, name, *a, **k: (
            card() if name == 'signoffs_input_create' else real(context, name, *a, **k)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_task_created_in_a_project_carries_the_project_decision(self):
        self.project_filed()
        self.conversation()
        made = self.call('tasks_create', {'title': 'Email Harlow'})
        self.assertIn('Reusable cards for every shop.', made['data']['timeline'])
        self.assertNotIn('Task "Email Harlow"', made['data']['timeline'])      # a level that holds nothing is not named
        self.assertEqual(made['data']['task']['title'], 'Email Harlow')

    def test_a_write_carries_only_what_the_conversation_does_not_hold_yet(self):
        self.project_filed()
        task = self.in_project('Plan the cards')
        self.file({'type': 'task', 'id': task['id'], 'project_id': self.project}, 'fact', 'Harlow replied.')
        self.conversation()
        self.assertIn('Reusable cards for every shop.', self.call('tasks_get', {'task_id': task['id']})['data']['timeline'])
        change = {'task_id': task['id'], 'changes': {'next_step': 'Draft it'}}
        self.assertNotIn('timeline', self.call('tasks_create', {'title': 'Email Harlow'})['data'])
        self.assertNotIn('timeline', self.call('tasks_update', change)['data'])
        # A level that changed since comes with the next write, alone, and then the conversation holds it too.
        self.project_filed('Cards are printed in blue.')
        changed = self.call('tasks_update', change)['data']['timeline']
        self.assertIn('Cards are printed in blue.', changed)
        self.assertEqual(len(changed.split('\n\n')), 1)
        self.assertNotIn('timeline', self.call('tasks_update', change)['data'])
        self.assertIn('unchanged since', self.call('tasks_get', {'task_id': task['id']})['data']['timeline'].split('\n\n')[0])

    def test_an_update_carries_the_chain(self):
        self.project_filed()
        task = self.in_project('Plan the cards')
        self.file({'type': 'task', 'id': task['id'], 'project_id': self.project}, 'fact', 'Harlow replied.')
        self.conversation()
        updated = self.call('tasks_update', {'task_id': task['id'], 'changes': {'next_step': 'Draft it'}})
        self.assertIn('Reusable cards for every shop.', updated['data']['timeline'])
        self.assertIn('Harlow replied.', updated['data']['timeline'])

    def test_a_card_carries_the_chain_of_its_task_or_the_levels_of_its_project_and_nothing_without_a_source(self):
        self.stub_card()
        self.project_filed()
        task = self.in_project('Plan the cards')
        self.file({'type': 'task', 'id': task['id'], 'project_id': self.project}, 'fact', 'Harlow replied.')
        self.conversation()
        form = {'title': 'Question', 'explanation': 'x'}
        asked = self.call('signoffs_input_create', {'request_key': 'a', 'form': form,
                                                    'source': {'type': 'task', 'id': task['id'], 'project_id': self.project}})
        self.assertEqual(len(asked['data']['timeline'].split('\n\n')), 2)
        self.assertIn('Reusable cards for every shop.', asked['data']['timeline'])
        self.assertIn('Harlow replied.', asked['data']['timeline'])
        self.conversation(SECOND)
        asked = self.call('signoffs_input_create', {'request_key': 'b', 'form': form,
                                                    'source': {'type': 'project', 'id': self.project}})
        self.assertEqual(asked['data']['timeline'].split('\n\n')[0][:30], 'Project "Example project" — wh')
        self.assertEqual(len(asked['data']['timeline'].split('\n\n')), 1)
        self.assertIn('Reusable cards for every shop.', asked['data']['timeline'])
        # A second card on the Project in the same conversation has nothing new to say.
        again = self.call('signoffs_input_create', {'request_key': 'c', 'form': form, 'source': {'type': 'project', 'id': self.project}})
        self.assertNotIn('timeline', again['data'])
        for source in ({}, {'source': {'type': 'table', 'id': 'prices'}}):
            with self.subTest(source=source):
                self.assertNotIn('timeline', self.call('signoffs_input_create', {'request_key': 'd', 'form': form, **source})['data'])

    def test_a_card_whose_source_is_named_by_public_id_carries_the_stored_records_timeline(self):
        self.stub_card()
        self.project_filed()
        task = self.in_project('Plan the cards')
        self.file({'type': 'task', 'id': task['id'], 'project_id': self.project}, 'fact', 'Harlow replied.')
        with self.db.transaction() as uow:
            named = {identity: host_public_ids.records.public_id(uow.connection, 'record', identity)
                     for identity in (self.project, task['id'])}
        self.assertNotIn(self.project, named.values())
        form = {'title': 'Question', 'explanation': 'x'}
        self.conversation()
        asked = self.call('signoffs_input_create', {'request_key': 'a', 'form': form,
                                                    'source': {'type': 'project', 'id': named[self.project]}})
        self.assertIn('Reusable cards for every shop.', asked['data']['timeline'])
        self.assertIn('Example project', asked['data']['timeline'])
        self.conversation(SECOND)
        asked = self.call('signoffs_input_create', {'request_key': 'b', 'form': form, 'source': {
            'type': 'task', 'id': named[task['id']], 'project_id': named[self.project]}})
        self.assertIn('Reusable cards for every shop.', asked['data']['timeline'])
        self.assertIn('Harlow replied.', asked['data']['timeline'])
        self.assertEqual(len(asked['data']['timeline'].split('\n\n')), 2)
        # A name that is no record's gets no timeline and no empty heading.
        self.assertNotIn('timeline', self.call('signoffs_input_create', {'request_key': 'c', 'form': form, 'source': {
            'type': 'project', 'id': 'zzzzzz'}})['data'])

    def test_a_write_by_a_caller_that_is_not_an_agent_has_no_timeline(self):
        self.project_filed()
        self.conversation()
        # The dashboard and internal callers write through the application itself.
        self.assertNotIn('timeline', self.ok(self.app.invoke(replace(self.ctx(self.lead), project_id=self.project), 'tasks_create',
                                                             {'title': 'Email Harlow'}, {'idempotency_key': str(uuid4())})))

        class OwnerCaller:
            scope = 'owner'
            exposes = lambda self, descriptor: True
            check_operation = validate_options = validate_arguments = lambda self, *a: None
            identity = lambda self, actor: (actor.principal.id,)
            invocation_context = lambda self, actor, **values: replace(self_.ctx(self_.worker), project_id=self_.project,
                                                                      review_project_id=self_.project)
        self_ = self
        self.transport.caller = OwnerCaller()
        value = plain(asyncio.run(self.transport._single_result_timed(
            'tasks_create', {'title': 'From the owner', 'idempotency_key': str(uuid4())},
            NS(principal=Principal(self.worker, 'agent')), 'request', {})))
        self.assertEqual(value['status'], 'ok', value)
        self.assertNotIn('timeline', value['data'])

    def test_receipts_batch_omits_write_timelines_without_delivering_or_advancing_revision(self):
        self.stub_card()
        actor = NS(principal=Principal(self.worker, 'agent'))

        async def authorize():
            return actor

        async def invoke(name, arguments, caller_actor, **kwargs):
            return await self.transport._single_result(name, arguments, caller_actor, **kwargs)

        cases = (
            ('tasks_create', lambda task: ('tasks_create', {'title': 'Email Harlow', 'idempotency_key': str(uuid4())}), True),
            ('tasks_update', lambda task: ('tasks_update', {
                'task_id': task['id'], 'changes': {'next_step': 'Draft it'}, 'idempotency_key': str(uuid4())}), True),
            ('card_task', lambda task: ('signoffs_input_create', {
                'request_key': 'tk', 'form': {'title': 'Q', 'explanation': 'x'},
                'source': {'type': 'task', 'id': task['id'], 'project_id': self.project},
                'idempotency_key': str(uuid4())}), True),
            ('card_project', lambda task: ('signoffs_input_create', {
                'request_key': 'pk', 'form': {'title': 'Q', 'explanation': 'x'},
                'source': {'type': 'project', 'id': self.project},
                'idempotency_key': str(uuid4())}), True),
            ('card_table', lambda task: ('signoffs_input_create', {
                'request_key': 'tb', 'form': {'title': 'Q', 'explanation': 'x'},
                'source': {'type': 'table', 'id': 'prices'},
                'idempotency_key': str(uuid4())}), False),
        )
        for label, build_op, expect_omitted in cases:
            with self.subTest(case=label):
                session = str(uuid4())
                self.conversation(session)
                self.transport.caller.ctx = replace(self.ctx(self.worker), project_id=self.project, review_project_id=self.project)
                project_item = {'type': 'project', 'id': self.project, 'project_id': self.project}
                initial_text = f'Initial project rule {label}.'
                self.file(project_item, 'decision', initial_text)
                task = self.in_project(f'Work {label}')
                self.file({'type': 'task', 'id': task['id'], 'project_id': self.project}, 'fact', f'Task fact {label}.')
                # Deliver the project level once, then advance it to a newer revision before the receipts batch.
                normal_first = plain(asyncio.run(self.transport._single_result('tasks_get', {'task_id': task['id']}, actor)))
                self.assertIn(initial_text, normal_first['data']['timeline'])
                earlier = self.recorded()
                newer_text = f'Newer project decision {label}.'
                self.file(project_item, 'decision', newer_text)

                op_name, op_args = build_op(task)
                arguments = {'result_detail': 'receipts', 'operations': [
                    {'id': 'write', 'operation': op_name, 'arguments': op_args}]}
                batches.validate_entries(arguments, self.registry)
                result = asyncio.run(batches.execute(arguments, invoke=invoke, authorize=authorize, registry=self.registry))
                self.assertEqual(result['status'], 'ok', result)
                self.assertEqual(result['data']['attempted'], 1)
                self.assertEqual(self.recorded(), earlier)

                receipt = mcp_outcomes.batch_receipts(mcp_outcomes.batch_index(mcp_presentation.finalize(result), receipts=True))
                row = receipt['data']['results'][0]
                if expect_omitted:
                    self.assertTrue(row.get('timeline_omitted'))
                    self.assertIn('normal tasks_get or timeline_get', receipt['result_cut']['note'])
                    self.assertIn('Project', receipt['result_cut']['note'])
                else:
                    self.assertNotIn('timeline_omitted', row)

                read_id = row['result']['data']['task']['id'] if op_name == 'tasks_create' else task['id']
                normal_after = plain(asyncio.run(self.transport._single_result('tasks_get', {'task_id': read_id}, actor)))
                self.assertIn(newer_text, normal_after['data']['timeline'])
                compacted = plain(asyncio.run(self.transport._single_result('tasks_get', {'task_id': read_id}, actor)))
                self.assertIn('unchanged since', compacted['data']['timeline'])

        # A failed write in receipts mode must not carry timeline_omitted.
        self.conversation(str(uuid4()))
        self.transport.caller.ctx = replace(self.ctx(self.worker), project_id=self.project, review_project_id=self.project)
        failed_batch = {'result_detail': 'receipts', 'operations': [{
            'id': 'bad', 'operation': 'tasks_update',
            'arguments': {'task_id': 'missing-task', 'changes': {'next_step': 'x'}, 'idempotency_key': str(uuid4())}}]}
        batches.validate_entries(failed_batch, self.registry)
        failed_result = asyncio.run(batches.execute(failed_batch, invoke=invoke, authorize=authorize, registry=self.registry))
        failed_receipt = mcp_outcomes.batch_receipts(mcp_outcomes.batch_index(mcp_presentation.finalize(failed_result), receipts=True))
        self.assertNotIn('timeline_omitted', failed_receipt['data']['results'][0])

    def test_a_repeated_write_a_batched_write_and_a_refusal_answer_alike(self):
        task = self.in_project('Plan the cards')
        self.conversation()
        self.transport.caller.ctx = replace(self.ctx(self.worker), project_id=self.project, review_project_id=self.project)
        actor = NS(principal=Principal(self.worker, 'agent'))
        write = {'task_id': task['id'], 'changes': {'next_step': 'Draft it', 'status': 'waiting', 'snoozed_until': '2030-01-02T09:00:00Z'}, 'idempotency_key': str(uuid4())}

        async def authorize():
            return actor

        def one(arguments):
            return plain(asyncio.run(self.transport._single_result('tasks_update', arguments, actor)))
        first = one(write)
        receipt = first['data']['task']
        self.assertEqual((receipt['revision'], receipt['status']), (task['revision'] + 1, 'waiting'))
        self.assertNotIn('next_step', receipt)
        self.assertEqual(one(write)['data'], first['data'])
        batch = plain(asyncio.run(batches.execute({'operations': [{'id': 'w', 'operation': 'tasks_update', 'arguments': write}]},
                                                  invoke=self.transport._single_result, authorize=authorize, registry=self.registry)))
        self.assertEqual(batch['data']['results'][0]['result']['data'], first['data'])
        refused = one({**write, 'expected_revision': task['revision'], 'idempotency_key': str(uuid4())})
        self.assertEqual((refused['status'], refused['error']['current_revision']), ('error', receipt['revision']))
        self.assertIn('Draft it', str(one({**write, 'response_detail': 'full'})['data']))

    def test_a_delivery_that_fails_leaves_the_write_as_it_was(self):
        self.stub_card()
        self.project_filed()
        task = self.in_project('Plan the cards')
        self.conversation()
        form = {'title': 'Question', 'explanation': 'x'}
        for target in ('chain', 'project_chain'):
            with patch.object(TimelineDelivery, target, side_effect=RuntimeError('broken')), self.assertLogs('qorqut.transport.mcp', 'ERROR'):
                made = self.call('tasks_create', {'title': 'Email Harlow'}) if target == 'chain' else self.call(
                    'signoffs_input_create', {'request_key': 'a', 'form': form, 'source': {'type': 'project', 'id': self.project}})
            self.assertNotIn('timeline', made['data'])
        self.assertEqual(self.recorded(), [])
        with patch.object(TimelineDelivery, 'chain', side_effect=RuntimeError('broken')), self.assertLogs('qorqut.transport.mcp', 'ERROR'):
            updated = self.call('tasks_update', {'task_id': task['id'], 'changes': {'next_step': 'Draft it'}})
        self.assertEqual((updated['data']['task']['id'], 'timeline' in updated['data']), (task['id'], False))


if __name__ == '__main__':
    unittest.main()
