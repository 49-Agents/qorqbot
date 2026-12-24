"""An agent's compaction handoff: what a filing writes, what it refuses, what the next conversation starts with and
which messages the handoff after it answers for. Over the real Task engine; the owner's messages are a list in the test."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import unittest
from unittest import mock
from uuid import uuid4

from qorqut_operations.contracts import DomainError, InvocationOptions, PolicyDecision, plain

from qorqut.composition.delegation import HOST_REVIEW_EXCEPTIONS
from qorqut.composition.policy import resolve_operation_policy
from qorqut.domains.compaction_handoff import CompactionHandoff, NAME

from test_single_source import Fixture

START = datetime(2026, 11, 18, 9, tzinfo=timezone.utc)
STOPPED = {'doing': 'Paying the creators one by one', 'last_action': 'Sent the Wise transfer to Liam; it was accepted',
           'next_action': 'Send the transfer to Sanzida', 'waiting_on': 'Nothing'}


def at(minutes):
    return (START + timedelta(minutes=minutes)).isoformat(timespec='microseconds').replace('+00:00', 'Z')


class FlareTextTests(unittest.TestCase):
    def test_handoff_requests_flares_for_unraised_rules_and_preferences(self):
        from qorqut.domains.compaction_handoff import ASK, FILE_DESCRIPTION
        for text in (ASK, FILE_DESCRIPTION):
            self.assertIn('rule or preference', text)
            self.assertIn('flare_raise', text)
            self.assertNotIn('experience_observation_file', text)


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
                     owner_inputs=NS(addressed=self.addressed))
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

    def say(self, text, minutes, *, thread=None):
        identity = ('thread:' if thread else 'chat:') + str(uuid4())
        place = {'type': 'task', 'id': thread, 'project_id': None, 'title': 'Pay creators'} if thread else None
        self.said.append({'id': identity, 'at': at(minutes), 'channel': 'thread' if thread else 'chat', 'place': place,
                          'text': text, 'redacted': False})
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
        self.assertIn('An entry whose Task has not changed since your last handoff writes nothing on the Task: start its note '
                      'with "Unchanged" and move on.', self.registry.get(NAME).description)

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

    def test_the_owner_and_a_delegated_identity_neither_file_nor_read_the_form(self):
        self.say('Pay the creators today.', 10)
        delegated = replace(self.ctx(self.lead), delegation_binding_id=str(uuid4()), delegation_assignment_id=str(uuid4()),
                            delegation_generation=1)
        for who in (self.ctx(self.owner), delegated):
            for operation, arguments in (('compaction_handoff_file', {'messages': [], 'stopped': STOPPED, 'workers': ''}),
                                         ('compaction_handoff_get', {})):
                # The delegation is judged by the handler itself, as the engine's own refusal of it is not installed here.
                with mock.patch.object(self.app, 'current_context', side_effect=lambda ctx, uow: ctx):
                    result = self.app.invoke(who, operation, {'scope': 'global', **arguments}, {'idempotency_key': str(uuid4())})
                self.assertEqual((result.status, result.error['code']), ('error', 'forbidden'))
        self.assertEqual(self.rows(), [])

    def test_every_role_may_call_both_tools(self):
        for role in ('ordubashy', 'global-worker', 'learning-applier'):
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

    def test_a_long_owner_message_is_cut_for_the_coordinator_only_and_a_worker_gets_it_whole(self):
        long = 'Pay everyone. ' + 'x' * 4986
        self.say(long, 10)
        for who, whole in ((self.lead, False), (self.worker, True)):
            with self.db.transaction() as uow:
                self.tool.ask(self.ctx(who), uow)
            with self.db.read() as uow:
                text = self.tool.opening(self.ctx(who), uow)['text']
            self.assertEqual((long in text, 'owner_input_get' in text), (whole, not whole))
            self.assertIn('…[cut: read all of it with owner_input_get ' if not whole else long, text)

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

    # -- the next conversation --------------------------------------------------------------------------------------

    def test_the_opening_quotes_the_owner_and_points_at_the_tasks_the_filing_wrote(self):
        self.say('Pay the creators today.\nLiam first.', 10)
        self.say('And book the car in.', 20, thread=self.pay)
        self.ok(self.invoke(self.lead, 'tasks_delegate', {'task_id': self.pay, 'worker_id': self.worker}))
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
        self.assertEqual((row['reason'], row['request_json']), ('context', {'used_tokens': 231000, 'window_tokens': 330000}))
        self.assertIn('ARRIVED WHILE YOU WERE FILING. You have not answered or acted on them.\n[2026-11-18 11:30 UTC, chat] Find me a dentist.',
                      self.open())
        self.assertEqual([message['text'] for message in self.form()], ['Find me a dentist.'])

    def test_context_ask_text_is_unchanged_and_owner_ask_adds_its_note(self):
        from qorqut.domains.compaction_handoff import ASK, HOLDS_COORDINATOR
        with self.db.transaction() as uow:
            _, context_request = self.tool.ask(self.ctx(self.lead), uow)
        self.assertEqual(context_request, ASK.format(messages='(none in this period: give an empty list for messages)',
                                                     holds=HOLDS_COORDINATOR))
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

    def test_rules_merge_flare_observations_with_older_filings(self):
        with self.db.transaction() as uow:
            run = uow.connection.execute
            run('PRAGMA defer_foreign_keys=ON')
            run("INSERT INTO experience_clusters(id,label,created_by,created_at) VALUES('cluster','Cluster',?,'x')", (self.lead,))
            def observation(identity, kind, text, time, author, run_id=None, class_id=None):
                run('INSERT INTO experience_observations(id,run_id,cluster_id,kind,subject,text,created_by,created_at,class_id) '
                    'VALUES(?,?,?,?,?,?,?,?,?)', (identity, run_id, 'cluster', kind, 'all', text, author, time, class_id))
            observation('old', 'owner_complaint', 'Old rule', '01', self.lead)
            observation('class', 'other', 'Class rule', '02', self.worker, 'r', 'owner_complaint')
            observation('kind', 'owner_complaint', 'Kind rule', '03', self.worker, 'r')
            observation('other', 'owner_complaint', 'Other agent', '04', self.worker, 'r')
            observation('excluded', 'owner_complaint', 'Approved rule', '05', self.worker, 'r')
            observation('failure', 'agent_failure', 'Failure', '06', self.worker, 'r')
            run("INSERT INTO flares(id,agent_id,raised_at,state) VALUES('mine',?,'x','closed')", (self.lead,))
            run("INSERT INTO flares(id,agent_id,raised_at,state) VALUES('theirs',?,'x','closed')", (self.worker,))
            for identity in ('class', 'kind', 'excluded', 'failure'):
                run("INSERT INTO flare_observations(flare_id,observation_id) VALUES('mine',?)", (identity,))
            run("INSERT INTO flare_observations(flare_id,observation_id) VALUES('theirs','other')")
            run("INSERT INTO agentic_delta_proposals(id,number,title,problem,change,state,created_by,created_at,updated_at,decided_at) "
                "VALUES('approved',1,'Title','Problem','Change','approved',?,'x','x','x')", (self.lead,))
            run("INSERT INTO agentic_delta_proposal_links(proposal_id,target_type,target_id) VALUES('approved','observation','excluded')")
            self.assertEqual(self.tool.rules(uow, self.lead), ['Old rule', 'Class rule', 'Kind rule'])
            for table in ('agentic_delta_proposal_links', 'agentic_delta_proposals', 'flare_observations', 'flares',
                          'experience_observations', 'experience_clusters'):
                run(f'DELETE FROM {table}')

    def test_the_opening_names_the_owner_rules_the_agent_filed_until_an_approved_proposal_names_them(self):
        with self.db.transaction() as uow:
            run = uow.connection.execute
            run('PRAGMA defer_foreign_keys=ON')
            run("INSERT INTO experience_clusters(id,label,created_by,created_at) VALUES('filed-by-agents','Filed by agents',?,'x')", (self.lead,))

            def filed(identity, who, kind, text, at, in_run=None):
                run('INSERT INTO experience_observations(id,run_id,cluster_id,kind,subject,text,created_by,created_at) VALUES(?,?,?,?,?,?,?,?)',
                    (identity, in_run, 'filed-by-agents', kind, 'all agents', text, who, at))
            filed('a', self.lead, 'owner_complaint', 'Ask every question  in a Signoff,\nnever in chat.', '2026-11-23T10:00:00Z')
            filed('b', self.lead, 'agent_failure', 'I guessed an identifier.', '2026-11-23T10:01:00Z')
            filed('c', self.worker, 'owner_complaint', 'Never send a LinkedIn note.', '2026-11-23T10:02:00Z')
            filed('d', self.lead, 'owner_complaint', 'x' * 500, '2026-11-23T10:03:00Z')
            filed('e', self.lead, 'owner_complaint', 'Seen by the extraction, not filed by the agent.', '2026-11-23T10:04:00Z', in_run='r1')
            self.assertEqual(self.tool.rules(uow, self.lead), ['Ask every question in a Signoff, never in chat.', 'x' * 399 + '…'])
            self.assertEqual(self.tool.rules(uow, self.worker), ['Never send a LinkedIn note.'])
            # A rule the owner rejected on its card is not listed; one approved or not yet checked is.
            run("UPDATE experience_observations SET owner_check='rejected' WHERE id='c'")
            self.assertEqual(self.tool.rules(uow, self.worker), [])
            run("UPDATE experience_observations SET owner_check='approved' WHERE id='c'")
            self.assertEqual(self.tool.rules(uow, self.worker), ['Never send a LinkedIn note.'])
            # A proposal that only waits leaves the rule listed; an approved one that names it takes it off the list.
            run("INSERT INTO agentic_delta_proposals(id,number,title,problem,change,state,created_by,created_at,updated_at) "
                "VALUES('p',1,'Questions as Signoffs','Asked in chat.','Ask in a Signoff.','waiting_for_approval',?,'x','x')", (self.lead,))
            run("INSERT INTO agentic_delta_proposal_links(proposal_id,target_type,target_id) VALUES('p','observation','a')")
            self.assertEqual(len(self.tool.rules(uow, self.lead)), 2)
            run("UPDATE agentic_delta_proposals SET state='approved', decided_at='x' WHERE id='p'")
            self.assertEqual(self.tool.rules(uow, self.lead), ['x' * 399 + '…'])
            for table in ('agentic_delta_proposal_links', 'agentic_delta_proposals', 'experience_observations', 'experience_clusters'):
                run(f'DELETE FROM {table}')
