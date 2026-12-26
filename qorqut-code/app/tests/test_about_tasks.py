"""A card keeps its Tasks: "about" links beside the waiting ones, kept by the owner's edit."""
from dataclasses import replace
import json
import unittest

import test_chat_message as chats
import test_inbox_signoff_notes as notes
import test_send_time as sends
import test_signoff_job_result as jobs
import test_signoff_sources as fixture
from qorqut.domains.timeline import Timeline
from qorqut.inbox.thread_views import related
from qorqut.transport import mcp
from qorqut.transport.mcp_presentation import present
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.signoffs.about import recipients
from qorqut_operations.contracts import InvocationOptions, new_id, plain

LINES = {'status_line': 'Waiting for the signed copy', 'next_step': 'File it once it arrives'}


class AboutTaskTests(unittest.TestCase):
    agent = notes.SignoffInboxNotesTests.agent
    coordinator = notes.SignoffInboxNotesTests.coordinator
    post = notes.SignoffInboxNotesTests.post
    posted = notes.SignoffInboxNotesTests.posted
    respond = notes.SignoffInboxNotesTests.respond
    setUp = notes.SignoffInboxNotesTests.setUp
    inbox_result = notes.SignoffInboxNotesTests.inbox_result
    item = notes.SignoffInboxNotesTests.item
    invoke = fixture.SignoffSourceTests.invoke
    task = fixture.SignoffSourceTests.task

    def card(self, ctx=None, key='question', about=None, **args):
        form = {'title': 'Choose a date', 'explanation': 'Which date works?', 'kind': 'question', 'selection_mode': 'none',
                'notes_required': True}
        options = {'idempotency_key': new_id(), **({} if about is None else {'about_tasks': about})}
        return self.app.invoke(ctx or self.ctx, 'signoffs_input_create',
                               {'scope': 'global', 'request_key': key, 'form': form, **args}, options)

    def made(self, **arguments):
        result = self.card(**arguments)
        self.assertEqual(result.status, 'ok', result.error)
        return plain(result.data)['signoff']

    def rows(self, table):
        with self.db.read() as uow:
            return [dict(row) for row in uow.connection.execute(f'SELECT * FROM {table}')]

    def link(self, signoff, task='work', **options):
        args = {'scope': 'global', 'signoff_id': signoff['id'], 'kind': 'about',
                'source': {'type': 'task', 'id': task, 'project_id': None}}
        return self.app.invoke(self.ctx, 'signoffs_source_link', args, {'idempotency_key': new_id(), **options})

    def test_an_answered_question_is_filed_on_the_one_task_it_is_about(self):
        one, two = self.made(about=['project-work']), self.made(key='both', about=['work', 'project-work'])
        with self.db.read() as uow:
            asked = [Timeline.asked_about(uow.connection.execute('SELECT * FROM signoffs WHERE id=?', (card['id'],)).fetchone(), uow)
                     for card in (one, two)]
        self.assertEqual((asked[0]['type'], asked[0]['id']), ('task', 'project-work'))
        self.assertIsNone(asked[1])

    def test_a_card_about_tasks_makes_none_wait_and_each_shows_it(self):
        before = self.task()
        signoff = self.made(about=['work', 'project-work', 'work'])
        self.assertEqual(sorted(row['task_id'] for row in self.rows('signoff_about_tasks')), ['project-work', 'work'])
        self.assertEqual(self.rows('signoff_source_links'), [])
        after = self.task()
        self.assertEqual((after['status'], after['input_needed'], after['revision']), (before['status'], False, before['revision']))
        with self.db.read() as uow:
            for project, identity in ((None, 'work'), (self.project, 'project-work')):
                item = {'type': 'task', 'id': identity, 'project_id': project}
                self.assertEqual(Timeline.further_reading(item, uow)['approvals'], 1)
                shown = related(self.private, self.ctx, {'source': item}, uow)
                self.assertIn(signoff['id'], str(shown))
        self.respond(signoff, notes='Tuesday')
        self.assertEqual(self.rows('signoff_submission_tasks'), [])

    def test_an_unknown_or_unreadable_task_refuses_the_call_before_a_card(self):
        for wanted in (['nothing'], ['work', 'nothing']):
            result = self.card(about=wanted)
            self.assertEqual((result.status, result.error['code']), ('error', 'validation_error'))
        outsider = replace(self.ctx, allowed_project_ids=frozenset())
        self.assertEqual(self.card(outsider, about=['project-work']).status, 'error')
        self.assertEqual(self.rows('signoffs'), [])

    def test_the_link_tool_records_and_removes_an_about_link_after_the_decision(self):
        signoff = self.made()
        self.respond(signoff, notes='Tuesday')
        waiting = self.app.invoke(self.ctx, 'signoffs_source_link', {'scope': 'global', 'signoff_id': signoff['id'],
            'source': {'type': 'task', 'id': 'work', 'project_id': None}}, {'idempotency_key': new_id()})
        self.assertEqual(waiting.status, 'error')
        result = self.link(signoff)
        self.assertEqual(result.status, 'ok', result.error)
        link = plain(result.data)['link']
        self.assertEqual(link['source'], {'type': 'task', 'id': 'work', 'project_id': None})
        self.assertEqual(plain(self.link(signoff).data)['link']['id'], link['id'])
        self.assertEqual(self.task()['status'], 'working')
        removed = self.app.invoke(self.ctx, 'signoffs_source_unlink', {'scope': 'global', 'signoff_id': signoff['id'],
            'kind': 'about', 'source': link['source'], 'link_id': link['id'], 'expected_link_revision': link['revision']},
            {'idempotency_key': new_id()})
        self.assertEqual(removed.status, 'ok', removed.error)
        self.assertEqual(self.rows('signoff_about_tasks'), [])

    def test_the_coordinator_alone_is_told_where_each_task_stands(self):
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET fields_json=? WHERE id='work'", (json.dumps({'$task': LINES}),))
            uow.connection.execute('UPDATE installation SET management_coordinator_id=?', (self.worker.principal_id,))
        signoff = self.made(ctx=self.worker, about=['work'])
        self.respond(signoff, notes='Tuesday')
        told = self.item(signoff['id'])['linked_tasks']
        self.assertEqual([(row['title'], row['status_line'], row['next_step']) for row in told],
                         [('Example work', LINES['status_line'], LINES['next_step'])])
        shown = present('inbox_list', self.inbox_result().to_dict(), 'compact')['data']['items']
        self.assertEqual([row['linked_tasks'] for row in shown if 'linked_tasks' in row], [told])
        with self.db.read() as uow:
            row = dict(uow.connection.execute("SELECT * FROM inbox_events WHERE source_id=?", (signoff['id'],)).fetchone())
            self.assertNotIn(LINES['status_line'], str(row))
            other = {}
            self.inbox.host.decorate_after_extensions(self.agent('session'), row, other, uow)
        self.assertEqual(other, {})

    def test_a_card_that_names_no_task_is_offered_the_open_tasks_of_its_recipient(self):
        about = self.signoffs.about
        with self.db.transaction() as uow:
            for identity, title, status in (('chat', 'Ask Sample Group about the hall', 'open'),
                                            ('closed', 'Sample Group, done', 'done'), ('near', 'Sample Grouping', 'open')):
                uow.repository('tasks', project_id=None).insert({'id': identity, 'title': title, 'status': status,
                                                                 'created_by': self.owner})
        addresses, names = recipients({'changes': [{'fields': [
            {'path': 'chat_id', 'after': '100@g.example'}, {'path': 'chat_name', 'after': 'Sample Group 🎉'},
            {'path': 'from_address', 'after': 'me@example.test'}, {'path': 'cc', 'after': ['ME@example.test']}]}]})
        self.assertEqual((addresses, names), ({'100@g.example'}, ['Sample Group']))
        signoff = self.made()
        with self.db.read() as uow:
            self.assertEqual([task['id'] for task in about.offers(self.ctx, signoff['id'], addresses, names, uow)], ['chat'])
            self.assertIn('names no Task', about.unnamed(self.ctx, signoff['id'], {}, uow))
            self.assertIsNone(about.unnamed(self.ctx, signoff['id'], {'task_id': 'chat'}, uow))
        self.assertEqual(self.link(signoff, 'chat').status, 'ok')
        with self.db.read() as uow:
            self.assertIsNone(about.unnamed(self.ctx, signoff['id'], {}, uow))


class OwnerEditTests(unittest.TestCase):
    _run_program = jobs.TestSignoffJobResult._run_program
    _prepare_send = jobs.TestSignoffJobResult._prepare_send
    _apply_send = jobs.TestSignoffJobResult._apply_send
    setUp = sends.SendTimeTests.setUp
    card = sends.SendTimeTests.card
    binding = sends.SendTimeTests.binding
    amend = sends.SendTimeTests.amend

    def links(self, card):
        with self.rt.database.read() as uow:
            return {table: sorted(row[0] for row in uow.connection.execute(
                f'SELECT {column} FROM {table} WHERE signoff_id=?', (card['id'],)))
                for table, column in (('signoff_source_links', 'source_id'), ('signoff_about_tasks', 'task_id'))}

    def raise_about(self, **options):
        result = self.rt.application.invoke(self.rt.worker, jobs.OPERATION, {'batch': 'b1'},
                                            InvocationOptions(idempotency_key=new_id(), **options))
        self.assertEqual(result.status, 'signoff_required', result.error)
        return self.card(result.signoff['id'])

    def test_the_owners_edits_keep_both_kinds_of_link_and_an_agents_replacement_keeps_none(self):
        with self.rt.database.transaction() as uow:
            for identity in ('waits', 'concerns'):
                uow.repository('tasks', project_id=None).insert({'id': identity, 'title': identity, 'status': 'working',
                                                'created_by': self.rt.owner.principal_id})
        card = self.raise_about(about_tasks=['concerns'])
        with self.rt.database.transaction() as uow:
            self.rt.signoffs.sources.link(self.rt.owner, card['id'], {'type': 'task', 'id': 'waits', 'project_id': None}, uow)
        expected = {'signoff_source_links': ['waits'], 'signoff_about_tasks': ['concerns']}
        first = self.amend(self.card(card['id']), batch='b2')
        second = self.amend(first, batch='b3')
        self.assertEqual([self.links(one) for one in (card, first, second)], [expected] * 3)
        current = self.card(second['id'])
        replacement = self.raise_about(supersedes_signoff_id=current['id'],
                                       expected_superseded_status_revision=current['status_revision'])
        self.assertEqual(self.links(replacement), {'signoff_source_links': [], 'signoff_about_tasks': []})


class CardCallTests(unittest.TestCase):
    setUp = chats.ChatMessageTests.setUp
    call = chats.ChatMessageTests.call
    ask = chats.ChatMessageTests.ask
    send = chats.ChatMessageTests.send

    def test_every_card_call_takes_about_tasks_and_says_when_a_card_names_none(self):
        with self.db.transaction() as uow:
            uow.repository('tasks', project_id=None).insert({'id': 'work', 'title': 'Example work', 'status': 'working',
                                                             'created_by': self.runtime.owner.principal_id})
        for name, arguments in (('signoffs_input_create', self.ask), ('example_send', self.send)):
            self.assertIn('about_tasks', mcp.tool_schema(self.app.registry, name, asks_owner=True)['properties'])
            _, answer = self.call(name, arguments(about_tasks=['work'], request_key='linked') if name != 'example_send'
                                  else arguments(about_tasks=['work']))
            self.assertNotIn('no_task', answer.get('data') or {}, answer)
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM signoff_about_tasks').fetchone()[0], 2)
        _, left_out = self.call('signoffs_input_create', self.ask(request_key='left-out'))
        self.assertIn('names no Task', left_out['data']['no_task'])
        _, none = self.call('signoffs_input_create', self.ask(request_key='none', about_tasks=[]))
        self.assertNotIn('no_task', none['data'])
        refused, answer = self.call('example_send', self.send(about_tasks=['nothing']))
        self.assertTrue(refused['is_error'])
        self.assertIn('nothing', answer['error']['message'])

    def test_an_earlier_card_to_the_same_address_offers_its_task_and_links_nothing(self):
        def prepare(ctx, args, options, uow):
            plan = PlanBuilder(ctx, 'example_mail', args, 'Send the text', namespace='global',
                               affected_scope={'kind': 'global'}).build()
            fields = [{'path': 'to', 'after': ['hall@example.test']}]
            return replace(plan, preview={**plain(plan.preview), 'changes': [{'fields': fields}]})
        self.modes['example_mail'] = 'signoff'
        self.app.registry.register(OperationDescriptor('example_mail', schema({'text': {'type': 'string'}}, ('text',)),
            effect_kind='records', supports_signoff=True, scope_kinds=frozenset({'global'}), exposure=frozenset({'mcp'}),
            global_capability='read_global_context', resolve_namespace=lambda ctx, args: 'global', prepare=prepare,
            apply=lambda ctx, plan, uow: {'sent': True}))
        with self.db.transaction() as uow:
            uow.repository('tasks', project_id=None).insert({'id': 'work', 'title': 'Book the hall', 'status': 'open',
                                                             'created_by': self.runtime.owner.principal_id})
        self.call('example_mail', self.send(about_tasks=['work']))
        _, answer = self.call('example_mail', self.send(text='Again'))
        self.assertRegex(answer['data']['no_task'], r'Open Tasks for this recipient: \w+ “Book the hall”')
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM signoff_about_tasks').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
