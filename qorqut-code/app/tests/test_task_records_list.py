"""``tasks_records_list``: the records of given extension record types, from Global and every project the caller may read,
grouped by project, in one call, under the same ``tasks_list`` authorization each of those scopes would answer."""
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import InvocationContext, PolicyDecision, Principal, plain
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.storage.database import Database
from qorqut_operations.tasks.operations import TASK_ENTRIES, TaskOperations
from qorqut_operations.tasks.record_types import FixedRecordTypes, RecordType, RecordTypes

from test_task_change_records import ports

STAMP = '2026-11-10T12:00:00Z'
TYPES = RecordTypes([
    RecordType('content', 'cms', 'task', 'Content', 'Contents',
               {'body': {'type': 'string'}, 'pinned': {'type': 'bool'}, 'words': {'type': 'int'}}),
    RecordType('post', 'cms', 'task', 'Post', 'Posts', {}),
])
KEYS = {'id', 'revision', 'title', 'status', 'task_type', 'record_type', 'parent_id', 'due', 'updated_at', 'fields'}


def profile(role):
    return {'status': 'active', 'role': {'id': role}, 'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}


class Policy:
    """Allow everything, except what a test lists: ``{(principal, project_id, operation): mode}``."""

    def __init__(self):
        self.modes = {}

    def resolve(self, context, descriptor, targets, uow):
        return PolicyDecision(self.modes.get((context.principal_id, context.project_id, descriptor.name), 'allow'), 'test')


class Harness(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Database(Path(temporary.name) / 'operations.sqlite3',
                           assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.coordinator, self.worker, self.stranger = (str(uuid4()) for _ in range(4))
        # Alpha and Beta are in every caller's reach; Gamma only in the owner's.
        self.alpha, self.beta, self.gamma = (str(uuid4()) for _ in range(3))
        with self.db.transaction() as uow:
            for identity, kind, name in ((self.owner, 'human', 'Owner'), (self.coordinator, 'agent', 'Ordubashy'),
                                          (self.worker, 'agent', 'Worker'), (self.stranger, 'human', 'Stranger')):
                uow.repository('principals').insert(dict(id=identity, kind=kind, display_name=name, active=1,
                                                         created_at=STAMP, updated_at=STAMP))
            uow.repository('installation').insert(dict(id='service', installation_id=str(uuid4()),
                                                       owner_principal_id=self.owner, created_at=STAMP, updated_at=STAMP))
            for identity, role in ((self.coordinator, 'ordubashy'), (self.worker, 'global-worker')):
                uow.repository('agent_profiles', project_id=None).insert(dict(
                    agent_id=identity, principal_id=identity, name=role, workspace='/tmp/' + role, status='active',
                    profile_json=profile(role), created_at=STAMP, updated_at=STAMP))
            for project, name in ((self.alpha, 'Alpha'), (self.beta, 'Beta'), (self.gamma, 'Gamma')):
                uow.repository('projects').insert({'id': project, 'slug': name.lower(), 'name': name,
                                                     'workspace': name.lower()})
        everything = frozenset({self.alpha, self.beta, self.gamma})
        self.owner_ctx = InvocationContext(Principal(self.owner, 'human'), allowed_project_ids=everything,
                                           global_capabilities=frozenset({'read_global_context'}), source='dashboard')
        self.stranger_ctx = InvocationContext(Principal(self.stranger, 'human'), allowed_project_ids=everything,
                                              global_capabilities=frozenset({'read_global_context'}), source='dashboard')
        # A registered global agent over MCP: no project selected unless a call names one.
        self.agent_ctx = InvocationContext(Principal(self.coordinator, 'agent'), allowed_project_ids={self.alpha, self.beta},
                                           global_capabilities=frozenset({'read_global_context'}), profile_revision=1, source='mcp')
        self.worker_ctx = InvocationContext(Principal(self.worker, 'agent'), allowed_project_ids={self.alpha, self.beta},
                                            global_capabilities=frozenset({'read_global_context'}), profile_revision=1, source='mcp')
        self.registry = OperationRegistry(TASK_ENTRIES)
        self.policy = Policy()
        self.app = Application(self.db, self.registry, policy=self.policy)
        noop = lambda *a, **k: None
        items = ItemResolver(self.app, [ItemContribution('test', ('task',), NS(
            resource=noop, resolve=noop, relationship_item=noop, fingerprint=noop))], candidates=NS(candidates=lambda *a: ()))
        self.tasks = TaskOperations(self.app, items, ports=ports())
        self.tasks.record_types = FixedRecordTypes(TYPES)
        for descriptor in self.tasks.descriptors():
            self.registry.register(descriptor)

    # -- helpers ---------------------------------------------------------------------------------------------------

    def create(self, project, title, *, record_type=None, fields=None, **extra):
        options = {'idempotency_key': str(uuid4()), **({'project_id': project} if project else {})}
        arguments = {'title': title, **({} if project else {'scope': 'global'}),
                     **({'record_type': record_type} if record_type else {}),
                     **({'fields': fields} if fields else {}), **extra}
        created = self.app.invoke(self.owner_ctx, 'tasks_create', arguments, options)
        self.assertEqual(created.status, 'ok', created.to_dict())
        return created.data['task']

    def set(self, task, **values):
        """Change one stored row directly: the reads under test are about what is stored, not how it was written."""
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE tasks SET ' + ','.join(f'{name}=?' for name in values)
                                   + ' WHERE project_id IS ? AND id=?',
                                   [*values.values(), task['project_id'], task['id']])

    def call(self, arguments, *, ctx=None):
        # A read: no idempotency receipt, no expected revision.
        return self.app.invoke(ctx or self.agent_ctx, 'tasks_records_list', arguments, {})

    def ok(self, result):
        self.assertEqual(result.status, 'ok', result.to_dict())
        return plain(result.data)

    def listed(self, arguments, *, ctx=None):
        """Every listed id, in the answer's order, across the groups."""
        return [record['id'] for group in self.ok(self.call(arguments, ctx=ctx))['groups'] for record in group['records']]

    # -- grouped and ordered ---------------------------------------------------------------------------------------

    def test_records_of_two_types_come_back_grouped_and_ordered(self):
        global_old = self.create(None, 'Global content', record_type='content', fields={'body': 'First'})
        global_new = self.create(None, 'Global post', record_type='post')
        alpha = self.create(self.alpha, 'Alpha content', record_type='content')
        beta_old = self.create(self.beta, 'Beta post', record_type='post')
        beta_new = self.create(self.beta, 'Beta content', record_type='content')
        self.create(self.alpha, 'Alpha plain')                    # no record type: never listed
        self.set(global_old, updated_at='2026-11-01T09:00:00.000000Z')
        self.set(global_new, updated_at='2026-11-03T09:00:00.000000Z')
        self.set(beta_old, updated_at='2026-11-01T09:00:00.000000Z')
        self.set(beta_new, updated_at='2026-11-04T09:00:00.000000Z')
        answer = self.ok(self.call({'record_types': ['content', 'post']}))
        self.assertEqual([(group['project_id'], group['name']) for group in answer['groups']],
                         [(None, 'Global'), (self.alpha, 'Alpha'), (self.beta, 'Beta')])
        self.assertEqual([record['title'] for record in answer['groups'][0]['records']],
                         ['Global post', 'Global content'])                    # newest change first inside a group
        self.assertEqual([record['title'] for record in answer['groups'][2]['records']], ['Beta content', 'Beta post'])
        self.assertEqual({record['id'] for group in answer['groups'] for record in group['records']},
                         {global_old['id'], global_new['id'], alpha['id'], beta_old['id'], beta_new['id']})
        shown = answer['groups'][0]['records'][1]
        self.assertEqual(set(shown), KEYS)
        self.assertEqual((shown['revision'], shown['status'], shown['task_type'], shown['record_type'], shown['parent_id']),
                         (global_old['revision'], 'open', 'task', 'content', None))
        self.assertEqual(shown['fields'], {'body': 'First'})

    def test_a_type_that_is_not_asked_for_is_left_out(self):
        content = self.create(None, 'Content', record_type='content')
        post = self.create(None, 'Post', record_type='post')
        self.assertEqual(self.listed({'record_types': ['content']}), [content['id']])
        self.assertEqual(self.listed({'record_types': ['post']}), [post['id']])

    def test_a_record_keeps_its_parent_and_due_date(self):
        parent = self.create(None, 'Parent', record_type='content')
        child = self.create(None, 'Child', record_type='content')
        self.set(child, parent_id=parent['id'], due='2026-12-01')
        shown = [record for group in self.ok(self.call({'record_types': ['content']}))['groups']
                 for record in group['records'] if record['id'] == child['id']][0]
        self.assertEqual((shown['parent_id'], shown['due']), (parent['id'], '2026-12-01'))

    def test_a_long_title_is_cut_like_the_overview(self):
        long_title = 'T' * 200
        task = self.create(None, long_title, record_type='content')
        shown = self.ok(self.call({'record_types': ['content']}))['groups'][0]['records'][0]
        self.assertEqual((len(shown['title']), shown['title'].endswith('…')), (180, True))
        self.assertEqual(shown['id'], task['id'])

    # -- state and archive -----------------------------------------------------------------------------------------

    def test_closed_records_are_left_out_unless_include_closed(self):
        done = self.create(None, 'Done', record_type='content')
        cancelled = self.create(None, 'Cancelled', record_type='content')
        current = self.create(None, 'Open', record_type='content')
        self.set(done, status='done')
        self.set(cancelled, status='cancelled')
        self.assertEqual(self.listed({'record_types': ['content']}), [current['id']])
        self.assertEqual(set(self.listed({'record_types': ['content'], 'include_closed': True})),
                         {done['id'], cancelled['id'], current['id']})

    def test_archived_records_are_never_returned(self):
        archived = self.create(None, 'Archived', record_type='content')
        self.set(archived, archived=1)
        current = self.create(None, 'Current', record_type='content')
        for arguments in ({'record_types': ['content']}, {'record_types': ['content'], 'include_closed': True}):
            self.assertEqual(self.listed(arguments), [current['id']], arguments)

    def test_records_of_a_type_no_longer_active_are_still_found(self):
        task = self.create(None, 'Ayla', record_type='content', fields={'body': 'Met at the summit.'})
        # The extension is switched off: the type is no longer active, and tasks_list finds the record all the same.
        self.tasks.record_types = FixedRecordTypes()
        self.assertEqual(self.listed({'record_types': ['content']}), [task['id']])

    # -- field values ----------------------------------------------------------------------------------------------

    def test_fields_hold_the_records_own_scalar_values(self):
        task = self.create(None, 'Ayla', record_type='content', fields={'body': 'Met at the summit.', 'pinned': True,
                                                                        'words': 3})
        # Stored values the engine never wrote: only a plain scalar is shown, a long string is cut.
        self.set(task, fields_json='{"$task": {"task_type": "task", "record_type": "content"}, "body": "' + 'x' * 600
                 + '", "pinned": false, "words": 4, "ratio": 0.5, "nothing": null, "list": ["a"], "object": {"a": 1},'
                   ' "$task_links": [{"id": "x"}]}')
        shown = self.ok(self.call({'record_types': ['content']}))['groups'][0]['records'][0]
        self.assertEqual(shown['fields'], {'body': 'x' * 500, 'pinned': False, 'words': 4, 'ratio': 0.5})
        self.assertNotIn('$task', shown['fields'])

    # -- scopes and callers ----------------------------------------------------------------------------------------

    def test_a_project_the_caller_may_not_read_is_skipped(self):
        alpha = self.create(self.alpha, 'Alpha content', record_type='content')
        gamma = self.create(self.gamma, 'Gamma content', record_type='content')
        answer = self.ok(self.call({'record_types': ['content']}))
        self.assertEqual([record['id'] for group in answer['groups'] for record in group['records']], [alpha['id']])
        self.assertEqual([group['name'] for group in answer['groups']], ['Alpha'])
        # The owner reaches every project, Gamma included.
        self.assertEqual(set(self.listed({'record_types': ['content']}, ctx=self.owner_ctx)),
                         {alpha['id'], gamma['id']})
        # A scope the policy denies is skipped as silently as one out of reach.
        self.policy.modes[(self.coordinator, self.alpha, 'tasks_list')] = 'deny'
        self.assertEqual(self.ok(self.call({'record_types': ['content']})), {'groups': []})

    def test_other_callers_are_forbidden(self):
        self.create(None, 'Content', record_type='content')
        for ctx in (self.worker_ctx, self.stranger_ctx):
            refused = self.call({'record_types': ['content']}, ctx=ctx)
            self.assertEqual((refused.status, refused.error['code']), ('error', 'forbidden'))

    # -- paging and validation -------------------------------------------------------------------------------------

    def test_the_cursor_continues_the_list_and_refuses_a_changed_filter(self):
        # Two records in Global and one in each project, so a page is continued across a group boundary.
        made = [self.create(None, 'Global old', record_type='content'), self.create(None, 'Global new', record_type='content'),
                self.create(self.alpha, 'Alpha record', record_type='content'),
                self.create(self.beta, 'Beta old', record_type='content'), self.create(self.beta, 'Beta new', record_type='content')]
        for task, stamp in zip(made, ('2026-11-01', '2026-11-05', '2026-11-03', '2026-11-02', '2026-11-04')):
            self.set(task, updated_at=f'{stamp}T09:00:00.000000Z')
        wanted = [made[number]['id'] for number in (1, 0, 2, 4, 3)]
        seen, cursor, first, pages = [], None, None, 0
        for _ in range(10):
            arguments = {'record_types': ['content'], 'limit': 2, **({'cursor': cursor} if cursor else {})}
            answer = self.ok(self.call(arguments))
            seen += [record['id'] for group in answer['groups'] for record in group['records']]
            pages += 1
            cursor = answer.get('cursor')
            first = first or cursor
            if not cursor:
                break
        self.assertEqual((seen, pages), (wanted, 3))
        self.assertEqual([group['name'] for group in answer['groups']], ['Beta'])   # the last page is Beta alone
        for changed in ({'record_types': ['post'], 'limit': 2, 'cursor': first},
                        {'record_types': ['content'], 'include_closed': True, 'limit': 2, 'cursor': first},
                        {'record_types': ['content'], 'limit': 2, 'cursor': 'not-a-cursor'}):
            refused = self.call(changed)
            self.assertEqual((refused.status, refused.error['code']), ('error', 'validation_error'), changed)
        # A continuation is bound to its caller too: the owner's own reach is not the agent's.
        refused = self.call({'record_types': ['content'], 'limit': 2, 'cursor': first}, ctx=self.owner_ctx)
        self.assertEqual((refused.status, refused.error['code']), ('error', 'validation_error'))

    def test_a_malformed_type_id_is_a_validation_error(self):
        for arguments in ({}, {'record_types': []}, {'record_types': ['Content']}, {'record_types': ['bad type']},
                          {'record_types': ['content', 'content']}, {'record_types': [f'type{number}' for number in range(9)]}):
            refused = self.call(arguments)
            self.assertEqual((refused.status, refused.error['code']), ('error', 'validation_error'), arguments)


if __name__ == '__main__':
    unittest.main()