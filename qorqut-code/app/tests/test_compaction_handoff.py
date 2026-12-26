"""An agent's compaction handoff: what a filing writes, what it refuses, what the next conversation starts with and
which messages the handoff after it answers for. Over the real Task engine; the owner's messages are a list in the test."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import re
from types import SimpleNamespace as NS
import unittest
from unittest import mock
from uuid import uuid4

from qorqut_operations.contracts import DomainError, InvocationOptions, PolicyDecision, plain

from qorqut.composition.review_exceptions import HOST_REVIEW_EXCEPTIONS
from qorqut.composition.policy import resolve_operation_policy
from qorqut.domains.compaction_handoff import CLOSES, GOES_ON, CompactionHandoff, NAME

import test_owner_inputs as inputs
from test_single_source import Fixture

START = datetime(2026, 11, 18, 9, tzinfo=timezone.utc)
STOPPED = {'doing': 'Paying the creators one by one', 'last_action': 'Sent the Wise transfer to Liam; it was accepted',
           'next_action': 'Send the transfer to Sanzida', 'waiting_on': 'Nothing'}


def at(minutes):
    return (START + timedelta(minutes=minutes)).isoformat(timespec='microseconds').replace('+00:00', 'Z')


class FlareTextTests(unittest.TestCase):
    def test_handoff_separates_explicit_preferences_from_flares(self):
        from qorqut.domains.compaction_handoff import ASK, FILE_DESCRIPTION
        for text in (ASK, FILE_DESCRIPTION):
            self.assertIn('preference', text)
            self.assertIn("owner's words", text)
            self.assertNotIn('owner_directive_capture', text)
            self.assertIn('flare_raise', text)
            self.assertNotIn('experience_observation_file', text)


class NoteWordingTests(unittest.TestCase):
    def test_where_names_the_record_a_note_was_written_on(self):
        from qorqut.domains.compaction_handoff import where
        for kind, title, said in (('signoff', 'Renew the domain', 'note on card "Renew the domain"'),
                                 ('task', 'Linden contract', 'note on Task "Linden contract"'),
                                 ('table', 'Suppliers', 'note on table "Suppliers"'),
                                 ('focus_card', 'Cash flow', 'note on focus card "Cash flow"')):
            with self.subTest(kind=kind):
                self.assertEqual(where({'channel': 'note', 'place': {'type': kind, 'id': 'record-1', 'project_id': None,
                                                                    'title': title}}), said)
        # A note whose record has no title, or cannot be read now, is named for what it is.
        self.assertEqual(where({'channel': 'note', 'place': {'type': 'signoff', 'id': 'x', 'project_id': None, 'title': None}}),
                         'note')
        self.assertEqual(where({'channel': 'note', 'place': None}), 'note')
        # Chat and thread keep their words.
        self.assertEqual(where({'channel': 'chat', 'place': None}), 'chat')
        self.assertEqual(where({'channel': 'thread', 'place': {'type': 'task', 'id': 'x', 'project_id': None,
                                                               'title': 'Pay creators'}}), 'thread on task "Pay creators"')
        self.assertEqual(where({'channel': 'thread', 'place': {'type': 'task', 'id': 'x', 'project_id': None, 'title': None}}),
                         'thread')


class HandoffCase(Fixture):
    """The filing tool over the real Task engine, with the owner's messages as a list. Holds no test of its own."""

    def setUp(self):
        super().setUp()
        self.now = START + timedelta(hours=2)
        self.said = []
        self.project = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('projects').insert({'id': self.project, 'name': 'Example project', 'slug': 'example',
                                                 'workspace': 'example'})
        runtime = NS(application=self.app, registry=self.registry, domains=NS(tasks=self.tasks),
                     owner_inputs=NS(addressed=self.addressed, unlisted=lambda ctx, uow, **period: []))
        self.tool = CompactionHandoff(runtime, clock=lambda: self.now).register()
        self.app.review_exceptions = HOST_REVIEW_EXCEPTIONS      # as the service composes the engine
        self.pay = self.task(self.lead, 'Pay creators')['id']
        made = self.app.invoke(replace(self.ctx(self.lead), project_id=self.project), 'tasks_create', {'title': 'Fix the car'},
                               {'idempotency_key': str(uuid4())})
        self.car = self.ok(made)['task']['id']

    def ctx(self, who):
        return replace(super().ctx(who), allowed_project_ids={self.project} if who == self.lead else ())

    # -- the owner's messages and the calls -------------------------------------------------------------------------

    def addressed(self, ctx, uow, *, since, until, ids=(), limit=100):
        return [message for message in self.said if since <= message['at'] < until or message['id'] in ids]

    def say(self, text, minutes, *, thread=None, note=None):
        """One owner message: a chat turn, a private thread message, or the owner's note on a card, a Task, a table or a
        focus card."""
        prefix = {'signoff': 'signoff-note', 'task': 'task-note', 'table': 'task-note', 'focus_card': 'focus-note'}
        identity = (prefix[note['type']] if note else 'thread' if thread else 'chat') + ':' + str(uuid4())
        place = ({'type': note['type'], 'id': note.get('id', str(uuid4())), 'project_id': None, 'title': note.get('title')}
                 if note else {'type': 'task', 'id': thread, 'project_id': None, 'title': 'Pay creators'} if thread else None)
        self.said.append({'id': identity, 'at': at(minutes), 'channel': 'note' if note else 'thread' if thread else 'chat',
                          'place': place, 'text': text, 'redacted': False})
        return identity

    def file(self, messages, who=None, **more):
        arguments = {'scope': 'global', 'messages': messages, 'stopped': STOPPED, 'workers': 'Scout holds nothing from me.', **more}
        return self.app.invoke(self.ctx(who or self.lead), 'compaction_handoff_file', arguments, {'idempotency_key': str(uuid4())})

    def filed(self, messages, **more):
        return plain(self.ok(self.file(messages, **more)))

    def form(self):
        return plain(self.ok(self.app.invoke(self.ctx(self.lead), 'compaction_handoff_get', {'scope': 'global'}, {})))['messages']

    def opening(self, tail=''):
        with self.db.read() as uow:
            return self.tool.opening(self.ctx(self.lead), uow, tail=tail)

    def open(self, **ids):
        """Start the next conversation from the waiting handoff, as the host does (``closed`` and ``session`` name the two)."""
        opening = self.opening()
        with self.db.transaction() as uow:
            self.tool.opened(uow, opening['id'], opening['unanswered'], **ids)
        return opening['text']

    def seen(self, task_id, project=None):
        with self.db.read() as uow:
            row = uow.repository('tasks', project_id=project).get(task_id)
            notes = [line['body'] for line in uow.connection.execute(
                "SELECT body FROM thread_messages WHERE item_id=? AND kind='comment' ORDER BY created_at, id", (task_id,))]
        return (row['fields_json'].get('$task') or {}).get('next_step'), notes

    def rows(self):
        with self.db.read() as uow:
            return [uow.repository('compactions').get(row['id']) for row in
                    uow.connection.execute('SELECT id FROM compactions ORDER BY requested_at, id')]


class CompactionHandoffTests(HandoffCase):
    # -- filing -----------------------------------------------------------------------------------------------------

    def test_unchanged_entries_after_whitespace_normalization_write_nothing_and_still_open(self):
        self.say('Pay the creators today.', 10)
        message = {'id': 'm1', 'status': 'partly', 'note': 'Half paid.', 'task_id': self.pay, 'next_step': 'Pay the rest'}
        task = {'task_id': self.car, 'note': 'Call the shop.', 'next_step': 'Ask the shop'}
        self.filed([message], tasks=[task])
        before_pay, before_car = self.seen(self.pay), self.seen(self.car, self.project)
        self.open()
        again = {**message, 'note': ' Half   paid.\n', 'next_step': 'Pay\n the rest'}
        again_task = {**task, 'note': 'Call  the shop.', 'next_step': ' Ask   the shop '}
        result = self.filed([again], tasks=[again_task])
        self.assertEqual(result['tasks'], [{'task_id': self.pay, 'set': 'nothing: unchanged since your last handoff'},
                                           {'task_id': self.car, 'set': 'nothing: unchanged since your last handoff'}])
        self.assertEqual((self.seen(self.pay), self.seen(self.car, self.project)), (before_pay, before_car))
        filing = next(row['filing_json'] for row in self.rows() if row['opened_at'] is None)
        self.assertEqual((filing['messages'][0]['note'], filing['messages'][0]['next_step']), (again['note'], again['next_step']))
        self.assertEqual((filing['tasks'][0]['note'], filing['tasks'][0]['next_step']), (again_task['note'], again_task['next_step']))
        self.assertIn('PARTLY:  Half   paid.', self.opening()['text'])

    def test_unchanged_entries_allow_absent_steps_but_stopped_and_also_open_still_write(self):
        self.say('Pay the creators today.', 10)
        message = {'id': 'm1', 'status': 'remaining', 'note': 'Not started.', 'task_id': self.pay, 'next_step': 'Pay'}
        task = {'task_id': self.car, 'note': 'Waiting.', 'next_step': 'Ask the shop'}
        self.filed([message], tasks=[task])
        before_pay, before_car = self.seen(self.pay), self.seen(self.car, self.project)
        self.open()
        other = self.task(self.lead, 'Another task')['id']
        result = self.filed([{**message, 'note': '  unCHanged since last time', 'next_step': ''}],
                            tasks=[{'task_id': self.car, 'note': 'Unchanged'}],
                            stopped={**STOPPED, 'task_id': other, 'also_open': [{'task_id': other, 'pending': 'Check it'}]})
        self.assertEqual(result['tasks'], [{'task_id': self.pay, 'set': 'nothing: unchanged since your last handoff'},
                                           {'task_id': self.car, 'set': 'nothing: unchanged since your last handoff'},
                                           {'task_id': other, 'set': 'note'}])
        self.assertEqual((self.seen(self.pay), self.seen(self.car, self.project)), (before_pay, before_car))
        notes = self.seen(other)[1]
        self.assertEqual(len(notes), 1)
        self.assertIn('conversation stopped here', notes[0])
        self.assertIn('started and not finished: Check it', notes[0])

    def test_unchanged_word_and_status_rules_are_applied_per_entry(self):
        self.say('First request.', 10)
        self.say('Second request.', 20)
        self.say('Third request.', 30)
        second = self.task(self.lead, 'Second task')['id']
        third = self.task(self.lead, 'Third task')['id']
        entries = [{'id': f'm{number}', 'status': 'remaining', 'note': 'Waiting.', 'task_id': task, 'next_step': 'Ask'}
                   for number, task in enumerate((self.pay, second, third), 1)]
        self.filed(entries)
        self.open()
        result = self.filed([{**entries[0], 'note': ' Waiting. '},
                             {**entries[1], 'status': 'partly', 'note': 'Unchanged'},
                             {**entries[2], 'note': 'Unchangedness is different.'}])
        self.assertEqual([item['set'] for item in result['tasks']],
                         ['nothing: unchanged since your last handoff', 'note and next step', 'note and next step'])
        self.assertEqual([len(self.seen(task)[1]) for task in (self.pay, second, third)], [1, 2, 2])

    def test_unchanged_entries_still_validate_and_changed_entries_write(self):
        self.say('First request.', 10)
        self.say('Second request.', 20)
        self.say('Third request.', 30)
        second = self.task(self.lead, 'Second task')['id']
        third = self.task(self.lead, 'Third task')['id']
        entries = [{'id': f'm{number}', 'status': 'remaining', 'note': 'Waiting.', 'task_id': task, 'next_step': 'Ask'}
                   for number, task in enumerate((self.pay, second, third), 1)]
        self.filed(entries)
        self.open()
        invalid = [{**entries[0], 'task_id': 'missing', 'note': 'Unchanged'}, *entries[1:]]
        self.refused(self.file(invalid), 'Task missing: no Task has this id')
        self.assertEqual([len(self.seen(task)[1]) for task in (self.pay, second, third)], [1, 1, 1])
        result = self.filed([{**entries[0], 'note': 'New information.'}, {**entries[1], 'next_step': 'Call'}, entries[2]])
        self.assertEqual([item['set'] for item in result['tasks']],
                         ['note and next step', 'note and next step', 'nothing: unchanged since your last handoff'])
        self.assertEqual([len(self.seen(task)[1]) for task in (self.pay, second, third)], [2, 2, 1])
        self.assertEqual(self.seen(second)[0], 'Call')

    def test_unchanged_entries_mixed_with_changes_write_only_the_changed_note(self):
        self.say('First request.', 10)
        self.say('Second request.', 20)
        first = {'id': 'm1', 'status': 'partly', 'note': 'First is waiting.', 'task_id': self.pay, 'next_step': 'Ask'}
        second = {'id': 'm2', 'status': 'partly', 'note': 'Second is waiting.', 'task_id': self.pay, 'next_step': 'Ask'}
        other = {'task_id': self.car, 'note': 'The shop is waiting.'}
        self.filed([first, second], tasks=[other])
        self.open()
        arguments = {'scope': 'global', 'messages': [{**first, 'note': 'Unchanged'}, {**second, 'note': 'Second is ready.'}],
                     'tasks': [{**other, 'note': 'Unchanged'}], 'stopped': STOPPED, 'workers': ''}
        with self.db.read() as uow:
            plan = self.tool.prepare(self.ctx(self.lead), arguments, InvocationOptions(), uow)
        markers = [(change.resource.resource_id, change.operation_name) for change in plan.changes
                   if change.action == 'policy_effect']
        self.assertEqual(markers, [(self.pay, 'tasks_update')])
        result = plain(self.ok(self.app.invoke(self.ctx(self.lead), NAME, arguments, {'idempotency_key': str(uuid4())})))
        self.assertEqual(result['tasks'][-1], {'task_id': self.car, 'set': 'nothing: unchanged since your last handoff'})
        latest = self.seen(self.pay)[1][-1]
        self.assertIn('Second is ready.', latest)
        self.assertNotIn('Unchanged', latest)
        self.assertEqual(len(self.seen(self.car, self.project)[1]), 1)

    def test_unchanged_entry_keeps_the_original_validation_when_the_filtered_write_is_denied(self):
        self.say('First request.', 10)
        self.say('Second request.', 20)
        first = {'id': 'm1', 'status': 'partly', 'note': 'First is waiting.', 'task_id': self.pay, 'next_step': 'Ask'}
        second = {'id': 'm2', 'status': 'partly', 'note': 'Second is waiting.', 'task_id': self.pay}
        self.filed([first, second])
        before = self.seen(self.pay)
        self.open()
        prepare = self.tasks.prepare

        def refuse_comment(operation, *args, **kwargs):
            if operation == 'tasks_comment':
                raise DomainError('validation_error', 'Filtered note was refused')
            return prepare(operation, *args, **kwargs)

        with mock.patch.object(self.tasks, 'prepare', side_effect=refuse_comment):
            refusal = self.file([{**first, 'note': 'Unchanged'}, {**second, 'note': 'Second is ready.'}])
        self.refused(refusal, f'Task {self.pay}: Filtered note was refused')
        self.assertEqual(self.seen(self.pay), before)
        self.assertEqual(len(self.rows()), 1)

    def test_unchanged_entries_compare_the_resolved_task_ids(self):
        self.say('First request.', 10)
        message_task = self.task(self.lead, 'Message task', id='case-alpha')['id']
        other_task = self.task(self.lead, 'Other task', id='case-beta')['id']
        message = {'id': 'm1', 'status': 'remaining', 'note': 'Waiting.', 'task_id': message_task, 'next_step': 'Ask'}
        task = {'task_id': other_task, 'note': 'Waiting too.', 'next_step': 'Check'}
        self.filed([message], tasks=[task])
        before = (self.seen(message_task), self.seen(other_task))
        self.open()
        result = self.filed([{**message, 'task_id': message_task.upper()}],
                            tasks=[{**task, 'task_id': other_task.upper()}])
        self.assertEqual(result['tasks'], [{'task_id': message_task, 'set': 'nothing: unchanged since your last handoff'},
                                           {'task_id': other_task, 'set': 'nothing: unchanged since your last handoff'}])
        self.assertEqual((self.seen(message_task), self.seen(other_task)), before)
        filing = next(row['filing_json'] for row in self.rows() if row['opened_at'] is None)
        self.assertEqual((filing['messages'][0]['task']['id'], filing['tasks'][0]['task']['id']), (message_task, other_task))

    def test_handoff_note_writes_the_thread_and_hook_without_any_inbox_event(self):
        self.say('Pay the creators today.', 10)
        with self.db.read() as uow:
            before = uow.connection.execute('SELECT count(*) FROM inbox_events').fetchone()[0]
        with mock.patch.object(self.tasks, 'on_change', wraps=self.tasks.on_change) as changed:
            result = self.file([{'id': 'm1', 'status': 'partly', 'note': 'Half paid.', 'task_id': self.pay,
                                 'next_step': 'Pay the rest'}], who=self.worker)
            self.ok(result)
            changed.assert_called_once()
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM inbox_events').fetchone()[0], before)
            self.assertEqual(uow.connection.execute('SELECT following,reason FROM thread_follows WHERE item_id=? AND principal_id=?',
                                                    (self.pay, self.worker)).fetchone()[:], (1, 'commenter'))
            kinds = [row[0] for row in uow.connection.execute('SELECT kind FROM thread_messages WHERE item_id=?', (self.pay,))]
            self.assertIn('system', kinds)
            self.assertIn('comment', kinds)
        self.assertEqual(self.seen(self.pay)[0], 'Pay the rest')
        self.ok(self.invoke(self.worker, 'tasks_comment', {'task_id': self.pay, 'text': 'An ordinary note.'}))
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM inbox_events').fetchone()[0], before + 1)

    def test_handoff_instruction_wording_names_the_quiet_turn_and_unchanged_entries(self):
        with self.db.transaction() as uow:
            _, request = self.tool.ask(self.ctx(self.lead), uow)
        self.assertIn('After it answers that the handoff is filed, stop without writing anything more: what you write in this '
                      'turn is not shown to the owner.', request)
        self.assertIn('If a Task has not changed since your last handoff, start its note with "Unchanged" and nothing is written '
                      'on it.', self.registry.get(NAME).description)

    def test_filing_writes_each_note_and_next_step_onto_its_task_and_keeps_the_handoff(self):
        self.say('Pay the creators today.', 10)
        self.say('And book the car in.', 20)
        result = self.filed(
            [{'id': 'm1', 'status': 'partly', 'note': 'Liam is paid; Sanzida is not.', 'task_id': self.pay, 'next_step': 'Lead pays Sanzida'},
             {'id': 'm2', 'status': 'done', 'note': 'Booked for Friday.'}],
            tasks=[{'task_id': self.car, 'note': 'The shop confirmed Friday 10:00.', 'next_step': 'Owner drops the car off Friday'}],
            stopped={**STOPPED, 'task_id': self.pay})
        self.assertEqual((result['filed'], result['messages']), (True, 2))
        self.assertEqual(result['tasks'], [{'task_id': self.pay, 'set': 'note and next step'}, {'task_id': self.car, 'set': 'note and next step'}])
        # One note per Task holds everything the handoff said about it; the owner's words are not copied into it.
        step, notes = self.seen(self.pay)
        self.assertEqual(step, 'Lead pays Sanzida')
        self.assertEqual(notes, ["Handoff: the owner's message of 2026-11-18 09:10 UTC is partly. Liam is paid; Sanzida is not.\n"
                                 'Handoff: the conversation stopped here. Step in progress: Paying the creators one by one. '
                                 'Last action and its result: Sent the Wise transfer to Liam; it was accepted. '
                                 'Next action: Send the transfer to Sanzida. Waiting on: Nothing.'])
        # A Task in a project is found by its id alone.
        self.assertEqual(self.seen(self.car, self.project), ('Owner drops the car off Friday', ['Handoff: The shop confirmed Friday 10:00.']))
        row, = self.rows()
        filing = row['filing_json']
        self.assertEqual((row['reason'], row['agent_id'], row['opened_at']), ('agent', self.lead, None))
        self.assertEqual([(entry['handle'], entry['status'], entry['task'] and entry['task']['id']) for entry in filing['messages']],
                         [('m1', 'partly', self.pay), ('m2', 'done', None)])
        self.assertEqual(filing['stopped']['task'], {'id': self.pay, 'project_id': None, 'title': 'Pay creators'})
        self.assertEqual(filing['tasks'][0]['task'], {'id': self.car, 'project_id': self.project, 'title': 'Fix the car'})
        self.assertNotIn('Pay the creators today', str(filing))

    def test_a_closed_task_gets_the_note_and_keeps_its_next_step(self):
        self.say('Pay the creators today.', 10)
        self.ok(self.invoke(self.lead, 'tasks_complete', {'task_id': self.pay, 'result': 'All paid'}))
        result = self.filed([{'id': 'm1', 'status': 'done', 'note': 'All paid.', 'task_id': self.pay, 'next_step': 'Nothing'}])
        self.assertEqual(result['tasks'], [{'task_id': self.pay, 'set': 'note'}])
        step, notes = self.seen(self.pay)
        self.assertFalse(step)
        self.assertEqual(notes[-1], "Handoff: the owner's message of 2026-11-18 09:10 UTC is done. All paid.")

    def test_a_filing_is_refused_with_every_reason_and_writes_nothing(self):
        self.say('Pay the creators today.', 10)
        self.say('And book the car in.', 20)
        self.say('Find me a dentist.', 30)
        refusal = self.refused(self.file(
            [{'id': 'm1', 'status': 'remaining', 'note': 'Not started.'},
             {'id': 'm3', 'status': 'partly', 'note': 'Asked two.', 'task_id': 'zzzzz'},
             {'id': 'm9', 'status': 'done', 'note': 'Nothing.'}]), 'The handoff was not filed.')
        self.assertEqual(plain(refusal['details'])['problems'], [
            'm1 is remaining and names no Task: give task_id, and create the Task first if none holds this work.',
            'm9 is not a listed message.',
            'No entry for: m2 (2026-11-18 09:20 UTC, chat: And book the car in.).',
            'Task zzzzz: no Task has this id'])
        self.assertEqual((self.rows(), self.seen(self.pay)), ([], (None, [])))

    def test_the_owner_neither_files_nor_reads_the_form(self):
        self.say('Pay the creators today.', 10)
        for who in (self.ctx(self.owner),):
            for operation, arguments in (('compaction_handoff_file', {'messages': [], 'stopped': STOPPED, 'workers': ''}),
                                         ('compaction_handoff_get', {})):
                # The delegation is judged by the handler itself, as the engine's own refusal of it is not installed here.
                with mock.patch.object(self.app, 'current_context', side_effect=lambda ctx, uow: ctx):
                    result = self.app.invoke(who, operation, {'scope': 'global', **arguments}, {'idempotency_key': str(uuid4())})
                self.assertEqual((result.status, result.error['code']), ('error', 'forbidden'))
        self.assertEqual(self.rows(), [])

    def test_every_role_may_call_both_tools(self):
        for role in ('ordubashy', 'session', 'learning-applier'):
            for name in ('compaction_handoff_get', NAME):
                self.assertEqual(resolve_operation_policy(name, {}, {}, self.registry, role_id=role, scope='global').mode, 'allow')
        for name in ('compaction_handoff_get', NAME):
            self.assertNotIn('Coordinator only', self.registry.get(name).description)

    def test_a_worker_files_its_own_handoff_without_workers_and_the_coordinator_may_not_leave_them_out(self):
        self.say('Pay the creators today.', 10)
        arguments = {'messages': [{'id': 'm1', 'status': 'partly', 'note': 'Half paid.', 'task_id': self.pay, 'next_step': 'Pay the rest'}],
                     'stopped': STOPPED}
        refusal = self.app.invoke(self.ctx(self.lead), 'compaction_handoff_file', {'scope': 'global', **arguments},
                                  {'idempotency_key': str(uuid4())})
        self.assertEqual(refusal.error['code'], 'validation_error')
        self.assertIn('workers is required of the coordinator', refusal.error['message'])
        self.assertEqual(self.rows(), [])
        result = plain(self.ok(self.app.invoke(self.ctx(self.worker), 'compaction_handoff_file', {'scope': 'global', **arguments},
                                               {'idempotency_key': str(uuid4())})))
        self.assertEqual((result['filed'], result['messages']), (True, 1))
        row, = self.rows()
        self.assertEqual((row['agent_id'], row['filing_json']['workers']), (self.worker, ''))
        with self.db.read() as uow:
            text = self.tool.opening(self.ctx(self.worker), uow)['text']
        self.assertIn('PARTLY: Half paid.', text)
        self.assertNotIn('YOUR WORKERS', text)

    def test_an_agent_reads_and_files_only_its_own_handoff(self):
        self.say('Pay the creators today.', 10)
        self.filed([{'id': 'm1', 'status': 'done', 'note': 'Paid.'}])
        mine, = self.rows()
        self.app.invoke(self.ctx(self.worker), 'compaction_handoff_file', {
            'scope': 'global', 'messages': [{'id': 'm1', 'status': 'done', 'note': 'Also paid.'}], 'stopped': STOPPED},
            {'idempotency_key': str(uuid4())})
        coordinator, worker = sorted(self.rows(), key=lambda row: row['agent_id'] != self.lead)
        self.assertEqual((coordinator['id'], coordinator['filing_json']['messages'][0]['note']), (mine['id'], 'Paid.'))
        self.assertEqual((worker['agent_id'], worker['filing_json']['messages'][0]['note']), (self.worker, 'Also paid.'))
        with self.db.read() as uow:
            self.assertEqual((self.tool.rows(uow, self.lead)[0]['id'], self.tool.rows(uow, self.worker)[0]['id']), (mine['id'], worker['id']))

    def role(self, role):
        """Give the fixture's worker another role."""
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id',?) WHERE agent_id=?",
                                   (role, self.worker))

    def test_a_long_owner_message_is_cut_for_an_agent_that_can_read_it_by_id_and_whole_for_any_other(self):
        long = 'Pay everyone. ' + 'x' * 4986
        said = self.say(long, 10)
        for who, role, whole in ((self.lead, None, False), (self.worker, None, False), (self.worker, 'learning-applier', False),
                                 (self.worker, 'watcher', True)):
            if role:
                self.role(role)
            with self.db.transaction() as uow:
                self.tool.ask(self.ctx(who), uow)
            with self.db.read() as uow:
                text = self.tool.opening(self.ctx(who), uow)['text']
            self.assertEqual((long in text, 'conversation_history_get' in text), (whole, not whole))
            self.assertIn(f'…[cut: read all of it with conversation_history_get {said}]' if not whole else long, text)

    def test_a_workers_opening_over_the_section_cap_names_the_open_folded_messages_by_id(self):
        said = [self.say(f'Request {number}. '.ljust(300, 'x'), number) for number in range(90)]
        entries = [{'id': f'm{number}', 'status': 'done', 'note': 'Done.'} for number in range(1, 91)]
        entries[1] = {'id': 'm2', 'status': 'partly', 'note': 'Half done.'}
        with self.db.transaction() as uow:
            self.tool.ask(self.ctx(self.worker), uow)
        self.ok(self.file(entries, who=self.worker))
        with mock.patch.multiple('qorqut.domains.compaction_handoff', OWNER_SECTION_CAP=6000, OWNER_WHOLE_ROOM=3000), \
                self.db.read() as uow:
            text = self.tool.opening(self.ctx(self.worker), uow)['text']
        section = text[text.index("THE OWNER'S MESSAGES TO YOU"):text.index('\n\nWHERE YOU STOPPED')]
        self.assertLessEqual(len(section), 6000)
        line, = [line for line in section.split('\n') if 'older messages are not listed' in line]
        self.assertTrue(line.endswith(f'; 1 of them still open: read each with conversation_history_get by its ID: {said[1]}.'), line)
        self.assertNotIn(said[0], text)                    # a closed one is only counted
        self.assertNotIn('conversation_history_search', text)

    def test_an_opening_under_the_section_cap_quotes_every_message_whole(self):
        words = [f'Request {number}. '.ljust(3000, 'x') for number in range(38)]
        for number, text in enumerate(words):
            self.say(text, number)
        self.filed([{'id': f'm{number}', 'status': 'done', 'note': 'Done.'} for number in range(1, 39)])
        self.say('Find me a dentist.', 100)
        listed = ''.join(f'\n[2026-11-18 09:{number:02d} UTC, chat] {text}\n    DONE: Done.' for number, text in enumerate(words))
        section = ("THE OWNER'S MESSAGES TO YOU, IN THEIR EXACT WORDS, AND WHERE EACH STANDS BY YOUR HANDOFF" + listed
                   + "\n\nTHE OWNER'S MESSAGES THAT ARRIVED WHILE YOU WERE FILING. You have not answered or acted on them.\n"
                   '[2026-11-18 10:40 UTC, chat] Find me a dentist.')
        self.assertTrue(110_000 < len(section) <= 120_000)
        self.assertIn(f'\n\n{section}\n\nWHERE YOU STOPPED\n', self.opening()['text'])

    def owner_section(self):
        text = self.opening()['text']
        return text[text.index("THE OWNER'S MESSAGES TO YOU"):text.index('\n\nWHERE YOU STOPPED')]

    def test_an_opening_over_the_section_cap_shortens_the_older_messages_to_a_line_each(self):
        words = [f'Request {number}. '.ljust(3000, 'x') for number in range(60)]
        said = [self.say(text, number) for number, text in enumerate(words)]
        entries = [{'id': f'm{number}', 'status': 'done', 'note': 'Done.'} for number in range(1, 61)]
        entries[0] = {'id': 'm1', 'status': 'partly', 'note': 'Half paid.', 'task_id': self.pay, 'next_step': 'n' * 100}
        entries[1] = {'id': 'm2', 'status': 'on_tasks', 'note': 'Split.', 'parts': [
            {'task_id': self.pay, 'part': 'Pay.', 'next_step': 'Pay'}, {'task_id': self.car, 'part': 'Book.', 'next_step': 'Book'}]}
        self.filed(entries)
        late = self.say('Find me a dentist. '.ljust(3000, 'y'), 100)
        section = self.owner_section()
        self.assertLessEqual(len(section), 120_000)
        # Every message once, oldest first.
        times = re.findall(r'^\[2026-11-18 (\d\d:\d\d) UTC', section, re.M)
        self.assertEqual(times, [f'09:{number:02d}' for number in range(60)] + ['10:40'])
        # One point in time: whole from there on, a line before it.
        whole = [text in section for text in (*words, 'Find me a dentist. '.ljust(3000, 'y'))]
        first = whole.index(True)
        self.assertEqual(whole, [False] * first + [True] * (61 - first))
        self.assertTrue(20 < first < 30, first)
        self.assertIn(f'BY YOUR HANDOFF\nOlder messages are shown as a line only: read one in full with conversation_history_get '
                      f'by the ID on its line.\n[2026-11-18 09:00 UTC] {said[0]} PARTLY: Task {self.pay}. Next step: {"n" * 80}…\n'
                      f'[2026-11-18 09:01 UTC] {said[1]} ON TASKS: Tasks {self.pay}, {self.car}.\n'
                      f'[2026-11-18 09:02 UTC] {said[2]} DONE\n', section)
        self.assertEqual(section.count('shown as a line only'), 1)
        self.assertTrue(late)

    def test_when_the_lines_alone_pass_the_section_cap_the_oldest_are_folded_into_one_counted_line(self):
        said = [self.say(f'Request {number}. '.ljust(200, 'x'), number / 100) for number in range(2000)]
        entries = [{'id': f'm{number}', 'status': 'done', 'note': 'Done.'} for number in range(1, 101)]
        entries[0] = {'id': 'm1', 'status': 'partly', 'note': 'Half paid.', 'task_id': self.pay}
        self.filed(entries)             # the other 1900 arrived while filing, so they count as open
        section = self.owner_section()
        self.assertLessEqual(len(section), 120_000)
        line, = [line for line in section.split('\n') if 'older messages are not listed' in line]
        count, unsettled = map(int, re.match(r'(\d+) older messages.*; (\d+) of them still open', line).groups())
        self.assertGreater(count, 100)
        self.assertEqual(count + len(re.findall(r'^\[2026', section, re.M)), 2000)
        self.assertEqual(unsettled, 1 + count - 100)
        since, until = re.search(r'since=(\S+) until=([^\s)]+)', line).groups()
        self.assertEqual([message['id'] for message in self.addressed(None, None, since=since, until=until)], said[:count])
        self.assertNotIn(said[0], section)
        # Half of the cap is the newest messages in their exact words.
        whole = [number for number in range(2000) if f'Request {number}. '.ljust(200, 'x') in section]
        self.assertEqual(whole, list(range(whole[0], 2000)))
        self.assertTrue(59_000 < len(section[section.index(f'Request {whole[0]}. '):]) <= 60_000)
        self.open()
        carried = self.form()[0]
        self.assertEqual((carried['text'][:11], carried['open']['status']), ('Request 0. ', 'partly'))

    def test_a_non_coordinator_files_an_open_message_without_a_task_and_the_coordinator_may_not(self):
        self.say('Pay the creators today.', 10)
        entry = {'id': 'm1', 'status': 'partly', 'note': 'Half paid; no Task holds it.'}
        refusal = self.app.invoke(self.ctx(self.lead), 'compaction_handoff_file', {'scope': 'global', 'messages': [entry], 'stopped': STOPPED,
                                                                                  'workers': ''}, {'idempotency_key': str(uuid4())})
        self.assertIn('m1 is partly and names no Task: give task_id, and create the Task first if none holds this work.', refusal.error['message'])
        self.ok(self.app.invoke(self.ctx(self.worker), 'compaction_handoff_file', {'scope': 'global', 'messages': [entry], 'stopped': STOPPED},
                                {'idempotency_key': str(uuid4())}))
        with self.db.read() as uow:
            text = self.tool.opening(self.ctx(self.worker), uow)['text']
        self.assertIn('[2026-11-18 09:10 UTC, chat] Pay the creators today.\n    PARTLY: Half paid; no Task holds it.', text)
        self.assertNotIn('Read: Task', text)

    def test_the_request_tells_each_agent_what_to_do_with_work_no_task_holds(self):
        self.say('Pay the creators today.', 10)
        for who, said in ((self.lead, 'so name the Task that really holds the work, and create one first where an open message has none. After'),
                          (self.worker, 'so name the Task that really holds the work; an open message that no Task holds is filed without one. After')):
            with self.db.transaction() as uow:
                _, request = self.tool.ask(self.ctx(who), uow)
            self.assertIn(said, request)

    def test_a_task_the_agent_may_not_write_on_is_a_listed_reason_and_filing_without_it_writes_nothing_there(self):
        self.say('Pay the creators today.', 10)
        resolve = self.app.policy.resolve
        self.app.policy.resolve = lambda ctx, descriptor, targets, uow: (
            PolicyDecision('deny', 'test') if descriptor.name in ('tasks_update', 'tasks_comment') else resolve(ctx, descriptor, targets, uow))
        entry = {'id': 'm1', 'status': 'partly', 'note': 'Half paid.', 'task_id': self.pay, 'next_step': 'Pay the rest'}
        arguments = {'scope': 'global', 'messages': [entry], 'stopped': STOPPED}
        refusal = self.app.invoke(self.ctx(self.worker), 'compaction_handoff_file', arguments, {'idempotency_key': str(uuid4())})
        self.assertEqual(refusal.error['code'], 'validation_error')
        self.assertEqual(plain(refusal.error['details'])['problems'], [
            f'Task {self.pay}: you may not write on this Task; leave its task_id out and say what matters in the note.'])
        self.assertEqual((self.rows(), self.seen(self.pay)), ([], (None, [])))
        # The coordinator is judged as before: a denied write is a bare denial.
        bare = self.app.invoke(self.ctx(self.lead), 'compaction_handoff_file', {**arguments, 'workers': ''}, {'idempotency_key': str(uuid4())})
        self.assertEqual(bare.error['code'], 'policy_denied')
        arguments['messages'] = [{key: value for key, value in entry.items() if key not in ('task_id', 'next_step')}]
        self.ok(self.app.invoke(self.ctx(self.worker), 'compaction_handoff_file', arguments, {'idempotency_key': str(uuid4())}))
        self.assertEqual(self.seen(self.pay), (None, []))

    def test_an_agent_that_may_write_on_tasks_has_its_note_and_next_step_written_on_the_task_it_names(self):
        self.say('Pay the creators today.', 10)
        entry = {'id': 'm1', 'status': 'partly', 'note': 'Half paid.', 'task_id': self.pay, 'next_step': 'Pay the rest'}
        self.ok(self.app.invoke(self.ctx(self.worker), 'compaction_handoff_file', {'scope': 'global', 'messages': [entry], 'stopped': STOPPED},
                                {'idempotency_key': str(uuid4())}))
        step, notes = self.seen(self.pay)
        self.assertEqual((step, len(notes)), ('Pay the rest', 1))
        self.assertIn('is partly. Half paid.', notes[0])

    def test_an_agent_with_no_owner_messages_is_asked_and_opened_in_plain_words(self):
        with self.db.transaction() as uow:
            _, request = self.tool.ask(self.ctx(self.worker), uow)
        self.assertNotIn('listed below', request)
        self.assertTrue(request.endswith("The owner's messages to give a status:\n(none in this period: give an empty list for messages)"))
        self.assertEqual(self.ok(self.app.invoke(self.ctx(self.worker), 'compaction_handoff_get', {'scope': 'global'}, {}))['messages'], ())
        self.ok(self.app.invoke(self.ctx(self.worker), NAME, {'scope': 'global', 'messages': [], 'stopped': STOPPED},
                                {'idempotency_key': str(uuid4())}))
        with self.db.read() as uow:
            text = self.tool.opening(self.ctx(self.worker), uow)['text']
        self.assertTrue(text.startswith('This conversation continues your work.'))
        self.assertEqual([part.split('\n')[0] for part in text.split('\n\n')[1:]], ['WHERE YOU STOPPED'])
        self.assertNotIn('THE OWNER', text)


    def test_filing_again_before_the_next_conversation_replaces_the_filing(self):
        self.say('Pay the creators today.', 10)
        self.filed([{'id': 'm1', 'status': 'remaining', 'note': 'Not started.', 'task_id': self.pay}])
        self.filed([{'id': 'm1', 'status': 'done', 'note': 'All paid.'}])
        row, = self.rows()
        self.assertEqual([entry['status'] for entry in row['filing_json']['messages']], ['done'])

    def test_only_the_conversation_that_was_asked_for_its_handoff_is_told_that_it_closes(self):
        running = 'qorqut.domains.compaction_handoff.store.live_session'
        self.say('Pay the creators today.', 10)
        entries = [{'id': 'm1', 'status': 'done', 'note': 'All paid.'}]
        unasked = self.filed(entries)
        self.assertEqual((unasked['closes_conversation'], unasked['next']), (False, GOES_ON))
        with self.db.transaction() as uow:
            self.tool.ask(self.ctx(self.lead), uow, context={'session_id': 'asked', 'asks': 1})
        with mock.patch(running, return_value={'conversation_id': 'asked'}):
            asked = self.filed(entries)
        self.assertEqual((asked['closes_conversation'], asked['next']), (True, CLOSES))
        # The row an earlier conversation left waiting is filled by the one running now, which nobody closes.
        with mock.patch(running, return_value={'conversation_id': 'later'}):
            self.assertFalse(self.filed(entries)['closes_conversation'])

    def test_a_handoff_filed_unasked_answers_up_to_the_newest_message_it_gives_a_status(self):
        self.say('Pay the creators today.', 10)
        self.say('And book the car in.', 20)
        late = self.say('Find me a dentist.', 30)
        self.refused(self.file([{'id': 'm1', 'status': 'done', 'note': 'Paid.'}, {'id': 'm3', 'status': 'done', 'note': 'Found.'}]),
                     'No entry for: m2')
        self.filed([{'id': 'm1', 'status': 'done', 'note': 'Paid.'}, {'id': 'm2', 'status': 'done', 'note': 'Booked.'}])
        opening = self.opening()
        self.assertIn("THE OWNER'S MESSAGES THAT ARRIVED WHILE YOU WERE FILING. You have not answered or acted on them.\n"
                      '[2026-11-18 09:30 UTC, chat] Find me a dentist.', opening['text'])
        self.assertEqual(opening['unanswered'], [])
        self.open()
        # It is a new message of the next period, listed once.
        self.assertEqual([(message['id'], message['text'], message['open']) for message in self.form()], [('m1', 'Find me a dentist.', None)])
        self.assertTrue(late)

    # -- the owner's notes on cards and Tasks ----------------------------------------------------------

    def test_a_note_on_a_card_is_listed_where_it_was_written_and_quoted_whole_in_the_opening(self):
        self.say('Ask for prices on both. Somebody in Oslo can collect it.', 10,
                 note={'type': 'signoff', 'id': 'card-1', 'title': 'Crate to Oslo'})
        self.assertEqual([(message['id'], message['where'], message['text']) for message in self.form()], [
            ('m1', 'note on card "Crate to Oslo"', 'Ask for prices on both. Somebody in Oslo can collect it.')])
        self.refused(self.file([]), 'No entry for: m1 (2026-11-18 09:10 UTC, note on card "Crate to Oslo": '
                                    'Ask for prices on both. Somebody in Oslo can collect it.).')
        self.assertEqual(self.rows(), [])
        self.filed([{'id': 'm1', 'status': 'done', 'note': 'Both asked for prices.'}])
        self.assertIn('[2026-11-18 09:10 UTC, note on card "Crate to Oslo"] Ask for prices on both. Somebody in Oslo can collect it.\n'
                      '    DONE: Both asked for prices.', self.opening()['text'])

    def test_a_note_left_open_is_listed_again_by_its_id_when_it_is_older_than_the_new_period(self):
        self.say('Ask for prices on all three.', 10, note={'type': 'signoff', 'title': 'Crate to Oslo'})
        self.say('Book the van.', 20, note={'type': 'task', 'id': self.car, 'title': 'Fix the car'})
        self.filed([{'id': 'm1', 'status': 'partly', 'note': 'Two asked.', 'task_id': self.pay, 'next_step': 'Ask the third'},
                    {'id': 'm2', 'status': 'done', 'note': 'Booked.'}])
        self.open()
        self.now += timedelta(hours=5)
        # The note is older than the new period; the id the last handoff was left open with carries it, and the done one stays out.
        self.assertEqual([(message['id'], message['text'], message['open']['status'], message['open']['note'])
                          for message in self.form()], [('m1', 'Ask for prices on all three.', 'partly', 'Two asked.')])
        self.filed([{'id': 'm1', 'status': 'done', 'note': 'All three asked.'}])
        self.open()
        self.now += timedelta(hours=5)
        # The one marked done is not carried: only what the new period holds is listed.
        self.assertNotIn('Ask for prices on all three.', [message['text'] for message in self.form()])

    def test_a_note_written_while_the_agent_was_filing_is_listed_as_having_arrived_then(self):
        self.say('Pay the creators today.', 10)
        with self.db.transaction() as uow:
            self.tool.ask(self.ctx(self.lead), uow)
        self.say('Stop all sends.', 150, note={'type': 'focus_card', 'title': 'Cash flow'})
        self.now += timedelta(minutes=40)
        self.filed([{'id': 'm1', 'status': 'done', 'note': 'Paid.'}])
        self.assertIn("THE OWNER'S MESSAGES THAT ARRIVED WHILE YOU WERE FILING. You have not answered or acted on them.\n"
                      '[2026-11-18 11:30 UTC, note on focus card "Cash flow"] Stop all sends.', self.open())

    # -- the next conversation --------------------------------------------------------------------------------------

    def test_the_opening_quotes_the_owner_and_points_at_the_tasks_the_filing_wrote(self):
        self.say('Pay the creators today.\nLiam first.', 10)
        self.say('And book the car in.', 20, thread=self.pay)
        self.ok(self.invoke(self.lead, 'tasks_update', {'task_id': self.pay, 'changes': {'worker_ids': [self.worker]}}))
        self.filed([{'id': 'm1', 'status': 'partly', 'note': 'Liam is paid; Sanzida is not.', 'task_id': self.pay, 'next_step': 'Lead pays Sanzida'},
                    {'id': 'm2', 'status': 'done', 'note': 'Booked for Friday.'}],
                   tasks=[{'task_id': self.car, 'note': 'The shop confirmed Friday 10:00.', 'next_step': 'Owner drops the car off Friday'}],
                   stopped={**STOPPED, 'task_id': self.pay, 'also_open': [{'task_id': self.car, 'pending': 'Ask the shop for the total'}]},
                   workers='Worker holds Pay creators and is waiting for the bank details.', not_recorded='The shop prefers calls.')
        text = self.opening(tail='YOU: Sent the transfer to Liam.')['text']
        for part in (
                'nothing of it is carried over except what follows',
                "THE OWNER'S MESSAGES TO YOU, IN THEIR EXACT WORDS, AND WHERE EACH STANDS BY YOUR HANDOFF\n"
                '[2026-11-18 09:10 UTC, chat] Pay the creators today.\nLiam first.\n'
                f'    PARTLY: Liam is paid; Sanzida is not. Read: Task "Pay creators" ({self.pay}). Next step: Lead pays Sanzida\n'
                '[2026-11-18 09:20 UTC, thread on task "Pay creators"] And book the car in.\n'
                '    DONE: Booked for Friday.',
                f'WHERE YOU STOPPED\nTask: "Pay creators" ({self.pay})\nStep in progress: Paying the creators one by one\n'
                'Last action and its result: Sent the Wise transfer to Liam; it was accepted\nNext action: Send the transfer to Sanzida\n'
                f'Waiting on: Nothing\nAlso started and not finished: "Fix the car" ({self.car}): Ask the shop for the total',
                'OTHER TASKS YOU WROTE A NOTE ON WHEN YOU STOPPED (the note is on each Task)\n'
                f'- "Fix the car" ({self.car}). Next step: Owner drops the car off Friday',
                'YOUR WORKERS\nWorker holds Pay creators and is waiting for the bank details.\n'
                f'Open Tasks with a worker now, from the records:\n- Worker: "Pay creators" ({self.pay})',
                'NOT ON ANY RECORD\nThe shop prefers calls.',
                'THE LAST MESSAGES OF THE CLOSED CONVERSATION, WORD FOR WORD\nYOU: Sent the transfer to Liam.'):
            self.assertIn(part, text)
        self.assertNotIn('NO HANDOFF WAS FILED', text)
        self.assertNotIn('RULES THE OWNER STATED', text)

    def test_an_open_message_is_listed_again_until_a_handoff_marks_it_done(self):
        first = self.say('Pay the creators today.', 10)
        self.say('And book the car in.', 20)
        self.filed([{'id': 'm1', 'status': 'partly', 'note': 'Liam is paid; Sanzida is not.', 'task_id': self.pay, 'next_step': 'Lead pays Sanzida'},
                    {'id': 'm2', 'status': 'done', 'note': 'Booked for Friday.'}])
        self.open()
        self.now += timedelta(hours=5)
        self.say('Find me a dentist.', 200)
        listed = self.form()
        self.assertEqual([(message['id'], message['text']) for message in listed], [('m1', 'Pay the creators today.'), ('m2', 'Find me a dentist.')])
        self.assertEqual(listed[0]['open'], {'status': 'partly', 'note': 'Liam is paid; Sanzida is not.', 'next_step': 'Lead pays Sanzida',
                                             'task': {'id': self.pay, 'project_id': None, 'title': 'Pay creators'}})
        self.filed([{'id': 'm1', 'status': 'done', 'note': 'Everyone is paid.', 'task_id': self.pay},
                    {'id': 'm2', 'status': 'remaining', 'note': 'Not started.', 'task_id': self.car}])
        text = self.open()
        self.assertIn('Pay the creators today.\n    DONE: Everyone is paid.', text)
        self.now += timedelta(hours=5)
        self.assertEqual([message['text'] for message in self.form()], ['Find me a dentist.'])
        self.assertEqual(len(self.rows()), 2)
        self.assertTrue(first)

    def test_a_handoff_that_was_asked_for_answers_the_list_fixed_when_it_was_asked(self):
        self.say('Pay the creators today.', 10)
        with self.db.transaction() as uow:
            identity, request = self.tool.ask(self.ctx(self.lead), uow, context={'used_tokens': 231000, 'window_tokens': 330000})
        self.assertIn("The owner's messages to give a status:\nm1 [2026-11-18 09:10 UTC, chat] Pay the creators today.", request)
        self.say('Find me a dentist.', 150)          # written after the request, before the filing
        self.now += timedelta(minutes=40)
        self.assertEqual([message['text'] for message in self.form()], ['Pay the creators today.'])
        result = self.filed([{'id': 'm1', 'status': 'done', 'note': 'Paid.'}])
        self.assertEqual(result['compaction_id'], identity)
        row, = self.rows()
        self.assertEqual((row['reason'], row['request_json']),
                         ('context', {'used_tokens': 231000, 'window_tokens': 330000, 'first_asked_at': row['requested_at']}))
        self.assertIn('ARRIVED WHILE YOU WERE FILING. You have not answered or acted on them.\n[2026-11-18 11:30 UTC, chat] Find me a dentist.',
                      self.open())
        self.assertEqual([message['text'] for message in self.form()], ['Find me a dentist.'])

    def test_context_ask_text_is_unchanged_and_owner_ask_adds_its_note(self):
        from qorqut.domains.compaction_handoff import ASK, HOLDS_COORDINATOR, STOP_AFTER
        with self.db.transaction() as uow:
            _, context_request = self.tool.ask(self.ctx(self.lead), uow)
        self.assertEqual(context_request, ASK.format(messages='(none in this period: give an empty list for messages)',
                                                     holds=HOLDS_COORDINATOR, end=STOP_AFTER))
        with self.db.transaction() as uow:
            self.tool.opened(uow, self.tool.rows(uow, self.lead)[0]['id'], ())
            _, owner_request = self.tool.ask(self.ctx(self.lead), uow, reason='owner',
                                             context={'session_id': 'old', 'asks': 1, 'note': 'Keep the launch decision.'})
        self.assertTrue(owner_request.startswith("The owner asked to compact this conversation now (/compact).\n"
                                                 "The owner's note for this handoff: «Keep the launch decision.»"))

    def test_owner_opening_says_who_compacted_the_conversation(self):
        with self.db.transaction() as uow:
            identity, _ = self.tool.ask(self.ctx(self.lead), uow, reason='owner',
                                        context={'session_id': 'before', 'asks': 1, 'note': None})
        text = self.opened_owner(identity)
        self.assertIn('Your previous conversation was closed because the owner compacted it (/compact),', text)
        self.assertNotIn('because its context was nearly full,', text)

    def opened_owner(self, identity):
        opening = self.opening()
        self.assertEqual(opening['id'], identity)
        with self.db.transaction() as uow:
            self.tool.opened(uow, identity, (), closed='before', session='after')
        return opening['text']

    def test_a_clear_row_is_opened_and_starts_the_next_form_period(self):
        self.say('Before the clear.', 10)
        self.filed([{'id': 'm1', 'status': 'done', 'note': 'Handled before the reset.'}])
        self.now += timedelta(microseconds=1)
        with self.db.transaction() as uow:
            row = self.tool.cleared(uow, self.lead, 'clear-key-0001', 'before', 'fresh')
        self.say('After the clear.', 130)
        self.now = START + timedelta(minutes=140)
        with self.db.read() as uow:
            waiting, before = self.tool.rows(uow, self.lead)
            continued = self.tool.continued(uow, self.lead, 'fresh')
        self.assertIsNone(waiting)
        self.assertEqual(before['reason'], 'clear')
        prior, = [item for item in self.rows() if item['reason'] == 'agent']
        self.assertEqual(prior['opened_json'], {'unanswered': [], 'closed': None, 'session': None})
        self.assertEqual(row['opened_json'], {'closed': 'before', 'session': 'fresh', 'unanswered': []})
        self.assertEqual(row['request_json'], {'key': 'clear-key-0001', 'session_id': 'before'})
        self.assertEqual(continued, {'conversation_id': 'before', 'at': row['opened_at'], 'reason': 'clear'})
        self.assertEqual([message['text'] for message in self.form()], ['After the clear.'])
        with self.db.transaction() as uow:
            identity, _ = self.tool.ask(self.ctx(self.lead), uow, reason='owner',
                                        context={'session_id': 'fresh', 'asks': 1, 'note': None})
            waiting = uow.repository('compactions').get(identity)
        self.assertEqual(waiting['listed_from'], row['listed_until'])
        self.assertEqual([message['text'] for message in self.form()], ['After the clear.'])

    def test_a_conversation_closed_without_a_filing_still_starts_from_the_owners_words(self):
        self.say('Pay the creators today.', 10)
        with self.db.transaction() as uow:
            self.tool.ask(self.ctx(self.lead), uow)
        text = self.open()
        self.assertIn('[2026-11-18 09:10 UTC, chat] Pay the creators today.\n    NO STATUS: your handoff did not say where this stands.', text)
        self.assertIn('NO HANDOFF WAS FILED before the previous conversation closed.', text)
        self.now += timedelta(hours=5)
        # The message never got a status, so the next handoff still answers for it.
        self.assertEqual([(message['text'], message['open']['status']) for message in self.form()], [('Pay the creators today.', 'remaining')])

    def test_an_opened_handoff_names_the_closed_and_the_fresh_conversation_and_the_fresh_one_leads_back_to_the_closed(self):
        def compact(**ids):
            with self.db.transaction() as uow:
                self.tool.ask(self.ctx(self.lead), uow)
            self.open(**ids)
            self.now += timedelta(hours=1)

        def continued(conversation, who=None):
            with self.db.read() as uow:
                return self.tool.continued(uow, who or self.lead, conversation)

        compact(closed='first', session='second')
        compact(closed='second', session='third')
        first, second = self.rows()
        self.assertEqual(first['opened_json'], {'unanswered': [], 'closed': 'first', 'session': 'second'})
        self.assertEqual(continued('second'), {'conversation_id': 'first', 'at': first['opened_at'], 'reason': 'context'})
        self.assertEqual(continued('third'), {'conversation_id': 'second', 'at': second['opened_at'], 'reason': 'context'})
        self.assertIsNone(continued('first'))                   # no compaction opened it
        self.assertIsNone(continued('elsewhere'))
        self.assertIsNone(continued('second', self.worker))     # another agent's conversation of that id
        # A row that names no conversation, or the same one twice, leads nowhere.
        compact()
        compact(closed='fourth', session='fourth')
        compact(closed='', session='fifth')
        self.assertEqual(self.rows()[2]['opened_json'], {'unanswered': [], 'closed': None, 'session': None})
        self.assertEqual([continued(conversation) for conversation in (None, 'fourth', 'fifth')], [None, None, None])
        # The newest row decides when two name the same fresh conversation.
        compact(closed='other', session='third')
        self.assertEqual(continued('third'), {'conversation_id': 'other', 'at': self.rows()[-1]['opened_at'], 'reason': 'context'})

    def test_opening_never_elevates_complaints_or_clipped_text_to_owner_rules(self):
        self.say("Check the invoice.", 10)
        self.filed([{"id": "m1", "status": "done", "note": "Checked."}])
        with self.db.transaction() as uow:
            run = uow.connection.execute
            run("INSERT INTO experience_clusters(id,label,created_by,created_at) VALUES('cluster','Cluster',?,'x')", (self.lead,))
            run("INSERT INTO flares(id,agent_id,raised_at,state) VALUES('mine',?,'x','closed')", (self.lead,))
            for identity, check in (("a", "approved"), ("b", "rejected"), ("c", None)):
                run("INSERT INTO experience_observations(id,cluster_id,kind,subject,text,created_by,created_at,owner_check) "
                    "VALUES(?,'cluster','owner_complaint','all',?,?,'x',?)",
                    (identity, "DO NOT REPLAY " + identity * 500, self.lead, check))
                run("INSERT INTO flare_observations VALUES('mine',?)", (identity,))
        text = self.opening()["text"]
        self.assertIn("Check the invoice.", text)
        self.assertIn("Follow the instructions and preferences you have now.", text)
        self.assertNotIn("preferences_list", text)
        self.assertNotIn("DO NOT REPLAY", text)
        self.assertNotIn("RULES THE OWNER STATED", text)


class UnlistedMessagesTests(unittest.TestCase):
    """The messages the opening leaves out, over the real read of the owner's messages."""
    write, turn, read = (getattr(inputs.OwnerInputsTests, name) for name in ('write', 'turn', 'read'))
    session = staticmethod(inputs.OwnerInputsTests.session)

    def setUp(self):
        inputs.OwnerInputsTests.setUp(self)
        self.tool = CompactionHandoff(self.runtime, clock=lambda: inputs.NOW)

    def opening_after(self, agent, ctx, count):
        """``agent``'s opening after ``count`` owner messages, one a minute from 09:00, and their ids."""
        said = [self.turn(agent, f'Request {number}.', inputs.at(9 + number // 60, number % 60))[0] for number in range(count)]
        with self.runtime.database.transaction() as uow:
            self.tool.ask(ctx, uow)
        with self.runtime.database.read() as uow:
            return self.tool.opening(ctx, uow)['text'], said

    def test_the_opening_counts_the_messages_it_leaves_out_and_names_the_read_that_returns_them(self):
        text, said = self.opening_after(self.lead, self.runtime.coordinator, 103)
        self.assertEqual(text.count('] Request '), 100)
        line, = [line for line in text.split('\n') if line.startswith('OWNER MESSAGES NOT LISTED')]
        self.assertIn('3 in chat, from 2026-11-12 09:00 UTC to 2026-11-12 09:02 UTC', line)
        since, until = re.search(r'since=(\S+) until=([^\s)]+)', line).groups()
        found = self.read({'since': since, 'until': until})
        self.assertEqual([item['id'] for item in found['items']], said[:3])

    def test_a_workers_opening_gives_the_count_and_names_no_tool_it_cannot_call(self):
        text, _ = self.opening_after(self.worker, self.runtime.worker, 103)
        self.assertIn('3 in chat, from 2026-11-12 09:00 UTC to 2026-11-12 09:02 UTC.', text)
        self.assertNotIn('conversation_history', text)

    def test_a_message_another_agent_sent_is_named_as_its_own(self):
        self.turn(self.worker, 'Book the hall.', inputs.at(9), via='chat', sender=self.lead)
        text, _ = self.opening_after(self.worker, self.runtime.worker, 1)
        self.assertIn('chat, from Ordubashy] Book the hall.', text)
        self.assertIn('chat] Request 0.', text)

    def test_nothing_left_out_gives_no_line(self):
        text, _ = self.opening_after(self.lead, self.runtime.coordinator, 100)
        self.assertEqual(text.count('] Request '), 100)
        self.assertNotIn('NOT LISTED', text)
