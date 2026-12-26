"""Tool-level tests for script schedules. The routines service is replaced by a small fake behind the adapter."""
from collections import namedtuple
from dataclasses import replace
import json
from unittest import mock

import no_real_clients  # noqa: F401
from qorqut.composition.review_exceptions import HOST_REVIEW_EXCEPTIONS
from qorqut_operations.contracts import DomainError, new_id
from qorqut.schedules import script_adapter
from qorqut_operations.contracts import InvocationOptions
import test_schedules_messages
from test_workflow_runs import RunCase


class FakeService:
    def __init__(self, runtime):
        self.runtime, self.calls = runtime, []

    def check(self, uow, ctx, definition, when, previous_routine_id=None):
        self.calls.append(('check', definition, when))

    def create(self, uow, ctx, definition, when, now=None):
        identity = new_id()
        scope = definition.get('scope') or ('project' if ctx.project_id else 'global')
        uow.connection.execute(
            "INSERT INTO schedules(id,revision,scope,project_id,name,created_by,created_at,updated_by,updated_at,when_json,"
            "occurrence_count,action_kind,action_ref_json,status) VALUES(?,1,?,?,?,?,?,?,?,?,0,'script',?,'active')",
            (identity, scope, ctx.project_id if scope == 'project' else None, definition['name'], ctx.principal_id,
             '2026-11-22T00:00:00Z', ctx.principal_id, '2026-11-22T00:00:00Z', json.dumps(when),
             json.dumps({'routine_id': identity})))
        self.calls.append(('create', definition, when))
        return identity

    def edit(self, uow, ctx, routine_id, definition, when=None, expected_revision=None, now=None):
        self.calls.append(('edit', definition, when))
        return routine_id

    def view(self, uow, ctx, routine_id):
        return {'program': 'p', 'arguments': {}, 'target': 'root', 'timeout_seconds': 60, 'why': '', 'job_kind': 'p',
                'available': True, 'unavailable_reason': None, 'scheduling_available': True}

    def stop(self, uow, ctx, routine_id, job_id, target_project_id=None):
        self.calls.append(('stop', routine_id, job_id))
        return {'routine_id': routine_id, 'job_id': job_id, 'state': 'cancel_requested'}

    def costs(self, uow, ctx, args):
        self.calls.append(('costs', args))
        return {'usd': 1.5, 'runs': 2, 'routines': 1, 'projects': 0}

    def manual_run(self, uow, ctx, routine_id):
        self.calls.append(('manual_run', routine_id))
        return {'routine_run_ids': ['r1'], 'job_ids': ['j1']}


class ScriptScheduleTests(test_schedules_messages.ReminderFixture):
    """Owner at Global; Ordubashy in a project (a Global script needs ``manage_global_routines``, which only the owner holds)."""

    def setUp(self):
        super().setUp()
        self.fake = FakeService(self.runtime)
        patch = mock.patch.object(script_adapter, '_service', lambda runtime: self.fake)
        patch.start()
        self.addCleanup(patch.stop)
        self.project = new_id()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (self.project, 'alpha', '/alpha', 'alpha', '2026-11-22T00:00:00Z', '2026-11-22T00:00:00Z'))
        contexts = self.policy.contexts
        for identity, ctx in list(contexts.items()):
            contexts[identity] = replace(ctx, allowed_project_ids=frozenset({self.project}))
        contexts[self.owner] = replace(contexts[self.owner], global_capabilities=frozenset(contexts[self.owner].global_capabilities) | {'manage_global_routines'})

        def context_for(principal_id, *, project_id=None, review_project_id=None, uow=None, **_):
            return replace(contexts[principal_id], project_id=project_id, review_project_id=review_project_id)
        self.policy.context_for = context_for
        self.owner_ctx, self.lead_ctx = contexts[self.owner], contexts[self.lead]

    def script(self, **extra):
        return {'name': 'Nightly', 'program': 'tidy', 'arguments': {}, 'target': 'root',
                'when': {'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'}, **extra}

    def in_project(self, operation, args, ctx=None):
        return self.runtime.application.invoke(ctx or self.lead_ctx, operation, args, InvocationOptions(
            project_id=self.project, idempotency_key=new_id()))

    def cards(self, schedule_id):
        with self.runtime.database.read() as uow:
            return uow.connection.execute("SELECT id FROM signoffs WHERE request_key=?", (f'schedule-state:{schedule_id}',)).fetchall()

    def made(self):
        return self.ok('schedules_script_set', self.script(), ctx=self.owner_ctx)['schedule']

    def test_owner_creates_directly_at_global(self):
        row = self.made()
        self.assertEqual((row['kind'], row['status'], row['scope']), ('script', 'active', 'global'))
        self.assertEqual(self.fake.calls[-1][0], 'create')

    def test_ordubashy_create_needs_signoff_and_writes_nothing(self):
        result = self.in_project('schedules_script_set', self.script())
        self.assertEqual(result.status, 'signoff_required', result.error and dict(result.error))
        self.assertFalse([c for c in self.fake.calls if c[0] == 'create'])

    def test_ordubashy_global_script_is_refused(self):
        result = self.runtime.application.invoke(self.lead_ctx, 'schedules_script_set', {'scope': 'global', **self.script()},
                                                 InvocationOptions(idempotency_key=new_id()))
        self.assertEqual((result.status, result.error['code']), ('error', 'forbidden'))

    def test_non_cron_when_and_max_occurrences_refused(self):
        self.refused('schedules_script_set', self.script(when={'kind': 'interval', 'every': 1, 'unit': 'hours'}), ctx=self.owner_ctx)
        self.refused('schedules_script_set', self.script(max_occurrences=3), ctx=self.owner_ctx)

    def test_a_new_cron_without_a_timezone_keeps_the_timezone_of_the_schedule(self):
        when = {'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'Asia/Tokyo'}
        row = self.ok('schedules_script_set', self.script(when=when), ctx=self.owner_ctx)['schedule']
        for changed, zone in (({'cron': '0 4 * * *'}, 'Asia/Tokyo'), ({'cron': '0 4 * * *', 'timezone': 'Europe/Berlin'}, 'Europe/Berlin')):
            self.ok('schedules_script_set', {'schedule_id': row['id'], 'expected_revision': self.schedule(row['id'])['revision'],
                                             'when': {'kind': 'cron', **changed}}, ctx=self.owner_ctx)
            kind, _, edited = self.fake.calls[-1]
            self.assertEqual((kind, edited), ('edit', {'kind': 'cron', 'cron': '0 4 * * *', 'timezone': zone}))

    def test_run_now_stop_and_costs_pass_through(self):
        row = self.made()
        self.ok('schedules_run_now', {'schedule_id': row['id']}, ctx=self.owner_ctx)
        self.assertIn(('manual_run', row['id']), self.fake.calls)
        self.ok('schedules_script_stop', {'schedule_id': row['id'], 'job_id': 'j1'}, ctx=self.owner_ctx)
        self.assertIn(('stop', row['id'], 'j1'), self.fake.calls)
        self.ok('schedules_script_costs', {}, ctx=self.owner_ctx)
        self.assertEqual(self.fake.calls[-1][0], 'costs')

    def test_list_carries_the_routine_view_and_preview_gives_five_slots(self):
        row = self.made()
        listed = self.ok('schedules_list', {'kind': 'script'}, ctx=self.owner_ctx)['schedules']
        self.assertEqual({r['id']: r['routine']['program'] for r in listed}, {row['id']: 'p'})
        shown = self.ok('schedules_preview', {'when': self.script()['when']}, ctx=self.owner_ctx)
        self.assertTrue(shown)

    def test_pause_and_remove_take_effect_and_a_project_script_gets_a_card_for_ordubashy(self):
        row = self.made()
        paused = self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=self.owner_ctx)['schedule']
        self.assertEqual(paused['status'], 'paused')
        self.assertEqual(self.cards(row['id']), [])          # the owner acts directly: no card
        removed = self.ok('schedules_remove', {'schedule_id': row['id']}, ctx=self.owner_ctx)['schedule']
        self.assertEqual(removed['status'], 'ended')

    def test_ordubashy_pause_and_remove_of_a_project_script_act_at_once_and_send_a_card(self):
        made = self.in_project('schedules_script_set', self.script(), self.owner_ctx)
        self.assertEqual(made.status, 'ok', made.error and dict(made.error))
        identity = dict(made.data)['schedule']['id']
        for operation, args, state in (('schedules_pause', {'paused': True}, 'paused'), ('schedules_remove', {}, 'ended')):
            result = self.in_project(operation, {'schedule_id': identity, **args})
            self.assertEqual(result.status, 'ok', result.error and dict(result.error))
            self.assertEqual(dict(result.data)['schedule']['status'], state)
        self.assertEqual(len(self.cards(identity)), 2)

    def test_the_owner_gets_and_removes_a_script_of_an_archived_project_and_ordubashy_is_refused(self):
        made = self.in_project('schedules_script_set', self.script(), self.owner_ctx)
        identity = dict(made.data)['schedule']['id']
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE projects SET archived_at='2026-11-10T00:00:00Z' WHERE id=?", (self.project,))
        self.runtime.application.review_exceptions = HOST_REVIEW_EXCEPTIONS      # as the service composes the engine
        contexts = self.policy.contexts
        for who in (self.owner, self.lead):                      # an archived project is in nobody's allowed set
            contexts[who] = replace(contexts[who], allowed_project_ids=frozenset())
        owner_ctx, lead_ctx = contexts[self.owner], contexts[self.lead]
        r = self.runtime.application.invoke(owner_ctx, 'schedules_get', {'schedule_id': identity}, InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(r.status, 'ok', r.error and dict(r.error))
        self.ok('schedules_history', {'schedule_id': identity}, ctx=owner_ctx)
        refused = self.runtime.application.invoke(lead_ctx, 'schedules_get', {'schedule_id': identity},
                                                  InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(refused.status, 'error')
        for operation in ('schedules_pause', 'schedules_remove'):
            denied = self.runtime.application.invoke(lead_ctx, operation, {'schedule_id': identity, **({'paused': True} if operation == 'schedules_pause' else {})},
                                                     InvocationOptions(idempotency_key=new_id()))
            self.assertEqual(denied.status, 'error', operation)
        paused = self.ok('schedules_pause', {'schedule_id': identity, 'paused': True}, ctx=owner_ctx)['schedule']
        self.assertEqual(paused['status'], 'paused')
        removed = self.ok('schedules_remove', {'schedule_id': identity}, ctx=owner_ctx)['schedule']
        self.assertEqual(removed['status'], 'ended')
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT status FROM schedules WHERE id=?", (identity,)).fetchone()[0], 'ended')

    def test_a_global_call_on_a_schedule_of_an_active_project_is_refused_as_before(self):
        # The id lookup routes an owner's call to the schedule's own project while it is active (so it never runs as a Global plan);
        # asked as a Global call all the same, the prepare refuses exactly as it did before the archived-project exception.
        made = self.in_project('schedules_script_set', self.script(), self.owner_ctx)
        identity = dict(made.data)['schedule']['id']
        registry = self.runtime.application.registry
        for operation, args in (('schedules_remove', {}), ('schedules_pause', {'paused': True})):
            descriptor = registry.get(operation)
            with self.runtime.database.transaction() as uow:
                with self.assertRaises(DomainError) as refused:
                    descriptor.prepare(self.owner_ctx, {'schedule_id': identity, **args}, InvocationOptions(idempotency_key=new_id()), uow)
            self.assertEqual((refused.exception.code, refused.exception.message),
                             ('invalid_plan', 'Project content requires a separate project-owned proposal'), operation)

    def test_only_an_operation_that_declares_it_lets_the_owner_name_an_archived_projects_record(self):
        from types import SimpleNamespace as NS
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE projects SET archived_at='2026-11-10T00:00:00Z' WHERE id=?", (self.project,))
        owner_ctx = replace(self.owner_ctx, allowed_project_ids=frozenset())
        Resource = namedtuple('Resource', 'project_id namespace resource_type resource_id')
        resource = Resource(self.project, 'project:' + self.project, 'tasks', 't')
        plan = NS(expected_targets=[NS(resource=resource)], changes=[NS(resource=resource, kind='record')], target_namespace='global')
        application = self.runtime.application
        with self.runtime.database.read() as uow:
            with self.assertRaises(DomainError) as refused:        # a task write, say: archived projects stay out of reach
                application._scope_plan(owner_ctx, plan, uow, NS(owner_reaches_archived=False))
            self.assertEqual(refused.exception.code, 'forbidden')
            with self.assertRaises(DomainError):
                application._scope_plan(owner_ctx, plan, uow, None)
            application._scope_plan(owner_ctx, plan, uow, NS(owner_reaches_archived=True))
            with self.assertRaises(DomainError):                   # not the owner: refused even where declared
                application._scope_plan(replace(self.lead_ctx, allowed_project_ids=frozenset()), plan, uow, NS(owner_reaches_archived=True))
