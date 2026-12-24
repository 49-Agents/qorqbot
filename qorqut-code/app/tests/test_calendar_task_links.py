"""Calendar Tasks remain host-side and follow event lifecycle and read authority."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, PolicyDecision, new_id, plain

from qorqut.calendar import invite
from qorqut.calendar.operations import CAPABILITY, CalendarOperations
from private_thread_runtime import build_runtime, report_task
from test_calendar_invite import Policy

OWNER, GUEST = 'owner@example.com', 'guest@example.com'
START, END = '2026-12-01T10:00:00+00:00', '2026-12-01T11:00:00+00:00'


class CalendarTaskLinksTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        runtime.registry = runtime.application.registry
        for task in ('task-one', 'task-two'):
            report_task(runtime, task)
        with runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET title='Other work' WHERE id='task-two'")
        self.events, self.calls = {}, []
        events, calls = self.events, self.calls

        class Provider:
            def __init__(self, identity, config, *, transport=None):
                self.identity = identity
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def events(self, args):
                return {'events': [dict(event) for event in events.values()], 'next_cursor': None}
            def get(self, calendar_id, event_id):
                calls.append(('get', event_id))
                if event_id not in events:
                    raise DomainError('not_found', 'No such event')
                return dict(events[event_id])
            def mutate(self, operation, args):
                calls.append((operation, dict(args)))
                if operation == 'calendar_event_create':
                    event_id = 'event-' + str(len(events) + 1)
                    event = {'id': event_id, 'revision': '1', 'title': args['title'],
                             'attendees': [{'email': email} for email in args.get('attendees', [])]}
                    events[event_id] = event
                    return {'event': dict(event)}
                event_id = args['event_id']
                if event_id not in events:
                    raise DomainError('not_found', 'No such event')
                if operation == 'calendar_event_delete':
                    del events[event_id]
                    return {'deleted': True, 'event_id': event_id}
                events[event_id].update(args.get('changes', {}))
                return {'event': dict(events[event_id])}

        def profile(principal, *, connection):
            row = connection.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?',
                                     (principal.id,)).fetchone()
            return SimpleNamespace(data=json.loads(row[0])), None
        runtime.resolver = SimpleNamespace(profile=profile)
        grants = {'read_global_context', CAPABILITY}
        with runtime.database.transaction() as uow:
            for agent in (runtime.coordinator, runtime.worker):
                row = uow.connection.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?',
                                             (agent.principal_id,)).fetchone()
                profile_data = json.loads(row[0])
                profile_data['scope']['global_capabilities'] = sorted(grants)
                uow.connection.execute('UPDATE agent_profiles SET profile_json=? WHERE agent_id=?',
                                       (json.dumps(profile_data), agent.principal_id))
        self.owner = replace(runtime.owner, global_capabilities=frozenset(grants))
        self.coordinator = replace(runtime.coordinator, global_capabilities=frozenset(grants))
        runtime.application.policy = Policy(self.coordinator)
        self.calendar = CalendarOperations(runtime, config={'main': {'provider': 'google', 'email': OWNER}},
                                           providers={'google': Provider}).register()
        self.create_args = {'connection_id': 'main', 'calendar_id': 'primary', 'title': 'Meeting',
                            'start': START, 'end': END, 'task': 'task-one'}

    def call(self, operation, args, *, ctx=None):
        return self.runtime.application.invoke(ctx or self.owner, operation, args,
                                               InvocationOptions(idempotency_key=new_id()))

    def ok(self, operation, args, *, ctx=None):
        result = self.call(operation, args, ctx=ctx)
        self.assertEqual('ok', result.status, plain(result.error))
        return plain(result.data)

    def event_target(self, event_id='event-1'):
        return {'connection_id': 'main', 'calendar_id': 'primary', 'event_id': event_id, 'revision': '1'}

    def linked_rows(self):
        with self.runtime.database.read() as uow:
            return [tuple(row) for row in uow.connection.execute(
                'SELECT connection_id, calendar_id, event_id, task_id FROM calendar_event_tasks')]

    def create_event(self):
        return self.ok('calendar_event_create', self.create_args)['event']['id']

    def approve(self, signoff):
        result = self.runtime.signoffs.review(
            self.owner, signoff['id'], decision='approve', proposal_revision=signoff['proposal_revision'],
            payload_hash=signoff['payload_hash'], expected_status_revision=signoff['status_revision'],
            idempotency_key=new_id())
        self.assertEqual('accepted', result.status, plain(result.error))
        self.assertIsNotNone(self.runtime.signoffs.run_one(signoff['id']))
        detail = self.runtime.signoffs.get(self.owner, signoff['id'])
        self.assertEqual('applied', plain(detail.data)['signoff']['state'])

    def test_creation_without_task_identifies_the_required_field(self):
        args = {key: value for key, value in self.create_args.items() if key != 'task'}
        for operation, extra in (('calendar_event_create', {}), (invite.INVITE, {'action': 'create', 'attendees': [GUEST]})):
            with self.subTest(operation=operation):
                result = self.call(operation, {**args, **extra}, ctx=self.coordinator)
                self.assertEqual('validation_error', result.error['code'])
                self.assertIn('task', str(result.error.get('field_errors', {})).lower())
        self.assertEqual([], self.calls)

    def test_creation_with_unknown_task_is_not_found(self):
        for operation, extra in (('calendar_event_create', {}), (invite.INVITE, {'action': 'create', 'attendees': [GUEST]})):
            with self.subTest(operation=operation):
                result = self.call(operation, {**self.create_args, 'task': 'missing', **extra}, ctx=self.coordinator)
                self.assertEqual('not_found', result.error['code'])
        self.assertEqual([], self.calls)

    def test_create_stores_link_and_list_and_get_show_it(self):
        event_id = self.create_event()
        self.assertEqual([('main', 'primary', event_id, 'task-one')], self.linked_rows())
        self.assertNotIn('task', self.calls[0][1])
        listed = self.ok('calendar_events_list', {'connection_id': 'main', 'calendar_id': 'primary',
                                                   'start': START, 'end': END})
        self.assertEqual({'id': 'task-one', 'title': 'Report work'}, listed['events'][0]['task'])
        fetched = self.ok('calendar_event_get', {key: value for key, value in self.event_target(event_id).items()
                                                  if key != 'revision'})
        self.assertEqual(listed['events'][0]['task'], fetched['event']['task'])

    def test_approved_invite_create_keeps_frozen_task_and_links_it(self):
        args = {**self.create_args, 'action': 'create', 'attendees': [GUEST]}
        result = self.call(invite.INVITE, args, ctx=self.coordinator)
        self.assertEqual('signoff_required', result.status, plain(result.error))
        args['task'] = 'task-two'
        self.assertEqual([], self.calls)
        self.approve(plain(result.signoff))
        self.assertEqual([('main', 'primary', 'event-1', 'task-one')], self.linked_rows())
        self.assertNotIn('task', self.calls[0][1])

    def test_update_relinks_or_keeps_link_and_never_sends_task_to_provider(self):
        event_id = self.create_event()
        target = self.event_target(event_id)
        self.ok('calendar_event_update', {**target, 'task': 'task-two', 'changes': {'title': 'Changed'}})
        self.assertEqual('task-two', self.linked_rows()[0][3])
        self.assertNotIn('task', self.calls[-1][1])
        self.ok('calendar_event_update', {**target, 'changes': {'title': 'Changed again'}})
        self.assertEqual('task-two', self.linked_rows()[0][3])

    def test_task_only_update_reads_event_and_relinks_without_provider_write(self):
        event_id = self.create_event()
        self.calls.clear()
        result = self.ok('calendar_event_update', {**self.event_target(event_id), 'task': 'task-two'}, ctx=self.coordinator)
        self.assertEqual([('get', event_id)], self.calls)
        self.assertEqual({'id': 'task-two', 'title': 'Other work'}, result['event']['task'])
        self.assertEqual('task-two', self.linked_rows()[0][3])

    def test_task_only_update_refuses_stale_revision(self):
        event_id = self.create_event()
        self.calls.clear()
        result = self.call('calendar_event_update', {**self.event_target(event_id), 'revision': 'stale',
                                                       'task': 'task-two'}, ctx=self.coordinator)
        self.assertEqual('revision_conflict', result.error['code'])
        self.assertEqual([('get', event_id)], self.calls)
        self.assertEqual('task-one', self.linked_rows()[0][3])

    def test_task_only_invite_edit_points_to_direct_update(self):
        event_id = self.create_event()
        self.calls.clear()
        result = self.call(invite.INVITE, {**self.event_target(event_id), 'action': 'edit', 'task': 'task-two'},
                           ctx=self.coordinator)
        self.assertEqual('no_invitation', result.error['code'])
        self.assertIn('calendar_event_update', result.error['message'])
        self.assertEqual('task-one', self.linked_rows()[0][3])

    def test_approved_invite_edit_relinks_and_cancel_removes_link(self):
        event_id = self.create_event()
        self.events[event_id]['attendees'] = [{'email': GUEST}]
        args = {**self.event_target(event_id), 'action': 'edit', 'task': 'task-two',
                'changes': {'title': 'New title'}}
        result = self.call(invite.INVITE, args, ctx=self.coordinator)
        self.assertEqual('signoff_required', result.status, plain(result.error))
        self.approve(plain(result.signoff))
        self.assertEqual('task-two', self.linked_rows()[0][3])
        self.assertNotIn('task', self.calls[-1][1])
        result = self.call(invite.INVITE, {**self.event_target(event_id), 'action': 'cancel'}, ctx=self.coordinator)
        self.assertEqual('signoff_required', result.status, plain(result.error))
        self.approve(plain(result.signoff))
        self.assertEqual([], self.linked_rows())

    def test_delete_removes_link_after_success(self):
        event_id = self.create_event()
        self.ok('calendar_event_delete', self.event_target(event_id))
        self.assertEqual([], self.linked_rows())

    def test_failed_delete_and_unreadable_relink_preserve_existing_link(self):
        event_id = self.create_event()
        self.calls.clear()
        result = self.call('calendar_event_update', {**self.event_target(event_id), 'task': 'missing',
                                                       'changes': {'title': 'Changed'}})
        self.assertEqual('not_found', result.error['code'])
        self.assertEqual([], self.calls)
        self.events.pop(event_id)
        result = self.call('calendar_event_delete', self.event_target(event_id))
        self.assertEqual('not_found', result.error['code'])
        self.assertEqual('task-one', self.linked_rows()[0][3])

    def test_series_occurrence_uses_series_link_and_unlinked_event_has_no_task(self):
        self.create_event()
        self.events['occurrence'] = {'id': 'occurrence', 'series_id': 'event-1'}
        self.events['external'] = {'id': 'external'}
        result = self.ok('calendar_events_list', {'connection_id': 'main', 'calendar_id': 'primary',
                                                   'start': START, 'end': END})
        by_id = {event['id']: event for event in result['events']}
        self.assertEqual({'id': 'task-one', 'title': 'Report work'}, by_id['occurrence']['task'])
        fetched = self.ok('calendar_event_get', {'connection_id': 'main', 'calendar_id': 'primary',
                                                  'event_id': 'occurrence'})
        self.assertEqual(by_id['occurrence']['task'], fetched['event']['task'])
        self.assertNotIn('task', by_id['external'])

    def test_occurrence_link_takes_precedence_and_survives_unlinked_series(self):
        self.create_event()
        self.events['occurrence'] = {'id': 'occurrence', 'revision': '1', 'series_id': 'event-1'}
        self.ok('calendar_event_update', {**self.event_target('occurrence'), 'task': 'task-two'})
        target = {'connection_id': 'main', 'calendar_id': 'primary', 'event_id': 'occurrence'}
        result = self.ok('calendar_event_get', target)
        self.assertEqual({'id': 'task-two', 'title': 'Other work'}, result['event']['task'])
        self.ok('calendar_event_delete', self.event_target('event-1'))
        result = self.ok('calendar_event_get', target)
        self.assertEqual({'id': 'task-two', 'title': 'Other work'}, result['event']['task'])

    def test_unreadable_task_is_not_found_on_create_and_id_only_on_read(self):
        self.create_event()
        previous = self.runtime.application.policy
        class DenyTask:
            def resolve(inner, ctx, descriptor, targets, uow):
                if descriptor.name == 'tasks_get' and ctx.principal_id == self.coordinator.principal_id:
                    return PolicyDecision('deny', 'test')
                return previous.resolve(ctx, descriptor, targets, uow)
            def context_for(inner, *args, **kwargs):
                return previous.context_for(*args, **kwargs)
        self.runtime.application.policy = DenyTask()
        result = self.call('calendar_event_create', self.create_args, ctx=self.coordinator)
        self.assertEqual('not_found', result.error['code'])
        result = self.ok('calendar_events_list', {'connection_id': 'main', 'calendar_id': 'primary',
                                                  'start': START, 'end': END}, ctx=self.coordinator)
        self.assertEqual({'id': 'task-one'}, result['events'][0]['task'])


if __name__ == '__main__':
    unittest.main()
