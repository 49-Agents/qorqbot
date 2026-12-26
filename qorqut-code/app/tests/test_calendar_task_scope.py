"""Calendar Task lookup follows the real Task engine across readable projects."""
from dataclasses import replace
import json
from types import SimpleNamespace

from qorqut.calendar.operations import CAPABILITY, CalendarOperations
from qorqut_operations.contracts import InvocationOptions, new_id, plain
from test_task_project_lookup import Harness


class ProjectTaskCalendarTests(Harness):
    def setUp(self):
        super().setUp()
        events = self.events = {}

        class Provider:
            def __init__(self, identity, config, *, transport=None):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def mutate(self, operation, args):
                identity = 'event-' + str(len(events) + 1)
                events[identity] = {'id': identity, 'revision': '1'}
                return {'event': dict(events[identity])}
            def events(self, args):
                return {'events': [dict(event) for event in events.values()]}

        def profile(principal, *, connection):
            row = connection.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?',
                                     (principal.id,)).fetchone()
            return SimpleNamespace(data=json.loads(row[0])), None
        with self.db.transaction() as uow:
            row = uow.connection.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?', (self.agent,)).fetchone()
            data = json.loads(row[0])
            data['role']['id'] = 'session'  # A session with a calendar toolkit can use the calendar.
            data['scope']['global_capabilities'].append(CAPABILITY)
            uow.connection.execute('UPDATE agent_profiles SET profile_json=? WHERE agent_id=?', (json.dumps(data), self.agent))
        runtime = SimpleNamespace(database=self.db, application=self.app, registry=self.registry,
                                  resolver=SimpleNamespace(profile=profile))
        CalendarOperations(runtime, config={'main': {'provider': 'test'}}, providers={'test': Provider}).register()
        self.calendar_owner = replace(self.owner_ctx, global_capabilities=self.owner_ctx.global_capabilities | {CAPABILITY})
        self.calendar_agent = replace(self.agent_ctx, global_capabilities=self.agent_ctx.global_capabilities | {CAPABILITY})

    def calendar_call(self, ctx, operation, args):
        return self.app.invoke(ctx, operation, args, InvocationOptions(idempotency_key=new_id()))

    def test_projects_are_located_and_unreadable_tasks_are_not_disclosed(self):
        reachable = self.create(self.alpha, title='Reachable work')
        hidden = self.create(self.gamma, title='Private work')
        args = {'connection_id': 'main', 'calendar_id': 'primary', 'title': 'Event',
                'start': '2026-12-01', 'end': '2026-12-02'}
        result = self.calendar_call(self.calendar_agent, 'calendar_event_create', {**args, 'task': reachable['id']})
        self.assertEqual('ok', result.status, plain(result.error))
        result = self.calendar_call(self.calendar_agent, 'calendar_event_create', {**args, 'task': hidden['id']})
        self.assertEqual('not_found', result.error['code'])
        result = self.calendar_call(self.calendar_owner, 'calendar_event_create', {**args, 'task': hidden['id']})
        self.assertEqual('ok', result.status, plain(result.error))
        result = self.calendar_call(self.calendar_agent, 'calendar_events_list', {
            'connection_id': 'main', 'calendar_id': 'primary', 'start': '2026-12-01', 'end': '2026-12-02'})
        self.assertEqual('ok', result.status, plain(result.error))
        events = plain(result.data)['events']
        self.assertEqual({'id': reachable['id'], 'title': 'Reachable work'}, events[0]['task'])
        self.assertEqual({'id': hidden['id']}, events[1]['task'])
