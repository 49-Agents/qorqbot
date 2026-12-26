"""Closing a record whose Task still owes an outcome succeeds, leaves the outcome open and says so in the result's warnings."""
from dataclasses import replace
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from qorqut.calendar.operations import CAPABILITY, CalendarOperations
from qorqut_operations.application.plans import UUID, schema
from qorqut_operations.background.programs import Program
from qorqut_operations.contracts import InvocationContext, Principal, plain
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.records.adapters import RecordArchive
from qorqut_operations.relationships.operations import RelationshipOperations
from qorqut_operations.relationships.ports import RelationshipPorts, ReviewEdit

from test_single_source import Fixture, LATER


class OwedOutcomesOnCloseTests(Fixture):
    def setUp(self):
        super().setUp()
        noop = lambda *a, **k: None

        def resource(ctx, item, uow):
            return 'data_tables', uow.repository('data_tables', project_id=ctx.project_id).get(item['id'], required=True)

        def resolve(ctx, item, uow, builder=None, **_):
            archived = item['type'] == 'table' and bool(resource(ctx, item, uow)[1]['archived'])
            return {**item, 'archived': archived}

        lookup = NS(resource=resource, resolve=resolve, relationship_item=lambda ctx, item, uow: item, fingerprint=noop)
        items = ItemResolver(self.app, [ItemContribution('test', ('task', 'table'), lookup)],
                             candidates=NS(candidates=lambda *a: ()))
        ports = RelationshipPorts(
            roles={'concerns': ('Concerns', 'Concerned by')}, workflow_roles={},
            materials=NS(matches=lambda *a: True, prepare=noop, apply=noop, filters={}, material_types=('document',), tags={}),
            archive=RecordArchive(items, None, direct_record_tables=()), navigation=NS(read=noop),
            review_edits={'tasks_update': ReviewEdit('task', 'task_id')})
        for descriptor in RelationshipOperations(items, ports).descriptors():
            self.registry.register(descriptor)

    def owed(self, task):
        result = self.ok(self.invoke(self.lead, 'tasks_outcome_add', {
            'task_id': task['id'], 'outcome_key': 'billing', 'description': 'Switch the billing ' + 'x' * 300,
            'source_ref': 'submission:1', 'evidence_key': 'provider:billing', 'evidence_requirement': 'Read it back',
            'next_actor_id': self.worker, 'next_check_at': LATER}))
        return plain(result['task']['outcomes'])[0]

    def state(self, outcome):
        return self.rows('SELECT state FROM task_outcomes WHERE id=?', outcome['id'])[0][0]

    def assert_named(self, result, task, outcome):
        self.ok(result)
        self.assertEqual(len(result.warnings), 1, result.to_dict())
        for part in (task['id'], outcome['id'], outcome['next_check_at'], 'still open', outcome['description'][:200]):
            self.assertIn(part, result.warnings[0])
        self.assertNotIn(outcome['description'][:201], result.warnings[0])
        self.assertEqual(self.state(outcome), 'open')

    def link(self, source, target):
        return self.ok(self.invoke(self.lead, 'relationships_create',
                                   {'source': source, 'target': target, 'role': 'concerns'}))['relationship']

    def unlink(self, edge):
        return self.invoke(self.lead, 'relationships_remove', {'relationship_id': edge['id']},
                           revision_of=('relationships', edge['id']))

    @staticmethod
    def item(task):
        return {'type': 'task', 'id': task['id']}

    def test_removing_a_relationship_names_the_owed_outcome(self):
        owing, other = self.task(self.lead, 'Bill the client'), self.task(self.lead, 'Call the client')
        outcome = self.owed(owing)
        self.assert_named(self.unlink(self.link(self.item(other), self.item(owing))), owing, outcome)

    def test_archiving_a_context_item_names_the_owed_outcome_of_a_related_task(self):
        # context_items_archive works in a project only, where a table write queues the project's own version job.
        self.programs.register(Program('tables.version', 1, schema({'version_id': UUID}, ('version_id',)), lambda *a: None))
        project = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('projects').insert({'id': project, 'slug': 'alpha', 'name': 'Alpha', 'workspace': 'alpha'})
        ctx = replace(self.ctx(self.lead), project_id=project, review_project_id=project,
                      allowed_project_ids=frozenset({project}))

        def call(operation, arguments, table=None, identity=None):
            options = {'idempotency_key': str(uuid4())}
            if table:
                options['expected_revision'] = self.rows(f'SELECT revision FROM {table} WHERE id=?', identity)[0][0]
            return self.app.invoke(ctx, operation, arguments, options)

        owing = self.ok(call('tasks_create', {'title': 'Bill the client'}))['task']
        outcome = plain(self.ok(call('tasks_outcome_add', {
            'task_id': owing['id'], 'outcome_key': 'billing', 'description': 'Switch the billing ' + 'x' * 300,
            'source_ref': 'submission:1', 'evidence_key': 'provider:billing', 'evidence_requirement': 'Read it back',
            'next_actor_id': self.worker, 'next_check_at': LATER}, 'tasks', owing['id'])))['task']['outcomes'][0]
        table = self.ok(call('tables_create', {'title': 'Invoices',
                                               'columns': [{'id': 'name', 'name': 'Name', 'type': 'text'}]}))['table']
        item = {'type': 'table', 'id': table['id']}
        self.ok(call('relationships_create', {'source': item, 'target': self.item(owing), 'role': 'concerns'}))

        def archive():
            return call('context_items_archive', {'item': item, 'archived': True}, 'data_tables', table['id'])
        self.assert_named(archive(), owing, outcome)
        again = archive()
        self.ok(again)
        self.assertEqual(again.warnings, ())

    def test_removing_a_crm_entry_names_the_owed_outcome(self):
        table = self.ok(self.invoke(self.lead, 'tables_create', {'title': 'Clients', 'table_kind': 'crm'}))['table']
        owing = self.task(self.lead, 'Acme', task_type='customer')
        outcome = self.owed(owing)
        entry = self.ok(self.invoke(self.lead, 'crm_entries_add', {'table_id': table['id'], 'record': self.ref(owing)},
                                    revision_of=('data_tables', table['id'])))['entry']
        remove = lambda: self.invoke(self.lead, 'crm_entries_remove', {'table_id': table['id'], 'entry_id': entry['id']},
                                     revision_of=('data_tables', table['id']))
        self.assert_named(remove(), owing, outcome)
        again = remove()
        self.ok(again)
        self.assertEqual(again.warnings, ())

    def test_deleting_a_calendar_event_names_the_owed_outcome(self):
        owing = self.task(self.lead, 'Meet the client')
        outcome = self.owed(owing)

        class Provider:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def mutate(self, operation, args):
                return {'deleted': True, 'event_id': args['event_id']}

        CalendarOperations(NS(application=self.app, registry=self.registry, database=self.db),
                           config={'main': {'provider': 'google', 'email': 'owner@example.com'}},
                           providers={'google': Provider}).register()
        with self.db.transaction() as uow:
            uow.connection.execute('INSERT INTO calendar_event_tasks(connection_id,calendar_id,event_id,task_id,created_by,'
                                   "created_at) VALUES('main','primary','event-1',?,?,?)", (owing['id'], self.owner, LATER))
        owner = InvocationContext(Principal(self.owner, 'human'), source='dashboard',
                                  global_capabilities={'read_global_context', CAPABILITY})
        result = self.app.invoke(owner, 'calendar_event_delete',
                                 {'connection_id': 'main', 'calendar_id': 'primary', 'event_id': 'event-1', 'revision': '1'},
                                 {'idempotency_key': str(uuid4())})
        self.assert_named(result, owing, outcome)

    def test_there_is_no_warning_when_every_outcome_is_settled(self):
        owing, other = self.task(self.lead, 'Bill the client'), self.task(self.lead, 'Call the client')
        outcome = self.owed(owing)
        # An outcome decision is the owner's, from the dashboard.
        revision = self.rows('SELECT revision FROM tasks WHERE id=?', owing['id'])[0][0]
        self.ok(self.app.invoke(replace(self.ctx(self.owner), source='dashboard'), 'tasks_outcome_decide', {
            'scope': 'global', 'task_id': owing['id'], 'outcome_id': outcome['id'],
            'expected_outcome_revision': outcome['revision'], 'decision': 'waive', 'reason': 'Not needed any more'},
            {'idempotency_key': str(uuid4()), 'expected_revision': revision}))
        result = self.unlink(self.link(self.item(owing), self.item(other)))
        self.ok(result)
        self.assertEqual(result.warnings, ())


if __name__ == '__main__':
    unittest.main()
