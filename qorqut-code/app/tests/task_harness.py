"""Shared fixture of the Task tests that need the real Task engine: an owner, the configured coordinator, a second
agent and the learning applier over two projects, and the transport's caller for whichever agent a test acts as."""
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from qorqut.composition.assembly import host_assembly
from qorqut.domains.tasks.closure import TaskClosure
from qorqut.service.changes import ChangeFeed
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import InvocationContext, PolicyDecision, Principal
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE
from qorqut_operations.storage.database import Database
from qorqut_operations.tasks.operations import TASK_ENTRIES, TaskOperations

from test_task_change_records import ports

STAMP = '2026-11-10T12:00:00Z'


class Harness(unittest.TestCase):
    """An owner, the configured coordinator, a worker and the learning applier over two projects. Every Task event is
    addressed to the coordinator, as the host routes a worker's closure."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Database(Path(temporary.name).resolve() / 'operations.sqlite3',
                           assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.lead, self.worker, self.applier = (str(uuid4()) for _ in range(4))
        self.alpha, self.beta = sorted(str(uuid4()) for _ in range(2))
        agents = ((self.lead, 'Ordubashy', ORDUBASHY_ROLE), (self.worker, 'Scout', LEARNING_APPLIER_ROLE),
                  (self.applier, 'Applier', LEARNING_APPLIER_ROLE))
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=self.owner, kind='human', display_name='Owner',
                active=1, created_at=STAMP, updated_at=STAMP))
            for identity, name, role in agents:
                uow.repository('principals').insert(dict(id=identity, kind='agent', display_name=name,
                    active=1, created_at=STAMP, updated_at=STAMP))
                uow.repository('agent_profiles', project_id=None).insert(dict(agent_id=identity, principal_id=identity,
                    name=name.lower(), workspace='/tmp/' + name.lower(),
                    status='active', profile_json={'status': 'active', 'role': {'id': role}, 'scope': {
                        'kind': 'ecosystem', 'project_id': None, 'global_capabilities': ['read_global_context']}},
                    created_at=STAMP, updated_at=STAMP))
            uow.repository('installation').insert(dict(id='service', installation_id=str(uuid4()),
                owner_principal_id=self.owner, management_coordinator_id=self.lead, created_at=STAMP, updated_at=STAMP))
            for project, name in ((self.alpha, 'Alpha'), (self.beta, 'Beta')):
                uow.repository('projects').insert({'id': project, 'slug': name.lower(), 'name': name,
                                                     'workspace': name.lower()})
        projects = frozenset({self.alpha, self.beta})
        self.contexts = {self.owner: InvocationContext(Principal(self.owner, 'human'), allowed_project_ids=projects,
                                                       global_capabilities={'read_global_context'}, source='dashboard')}
        for identity, _, _ in agents:
            self.contexts[identity] = InvocationContext(Principal(identity, 'agent'), allowed_project_ids=projects,
                global_capabilities={'read_global_context'}, profile_revision=1, source='mcp')
        self.registry = OperationRegistry(TASK_ENTRIES)
        self.app = Application(self.db, self.registry, policy=NS(resolve=lambda *a: PolicyDecision('allow', 'test')))
        noop = lambda *a, **k: None
        lookup = NS(resource=noop, resolve=noop, relationship_item=noop, fingerprint=noop)
        items = ItemResolver(self.app, [ItemContribution('test', ('task',), lookup)], candidates=NS(candidates=lambda *a: ()))
        routing = NS(routes=lambda *a: ((self.lead,), ()), snooze_routes=lambda *a: ())
        self.tasks = TaskOperations(self.app, items, ports=ports(routing=routing))
        for descriptor in self.tasks.descriptors():
            self.registry.register(descriptor)
        # The closure hook with stand-ins for the boards, Focus and reminders.
        self.tasks.on_change = TaskClosure(NS(follow_task=noop, clock=lambda: datetime.now(timezone.utc)),
                                           NS(release_task=noop), NS(release_task=noop))

    # -- calls ----------------------------------------------------------------------------------------------------

    def invoke(self, who, operation, arguments, project=None):
        options = {'idempotency_key': str(uuid4()), **({'project_id': project} if project else {})}
        return self.app.invoke(self.contexts[who], operation, {**arguments, **({} if project else {'scope': 'global'})},
                               options)

    def ok(self, result):
        self.assertEqual(result.status, 'ok', result.to_dict())
        return result.data['task']

    def task(self, project, title='Email the founding investors', who=None, **extra):
        return self.ok(self.invoke(who or self.owner, 'tasks_create', {'title': title, **extra}, project))

    def close(self, who, task, **extra):
        return self.invoke(who, 'tasks_complete', {'task_id': task['id'], **extra}, task['project_id'])

    def update(self, who, task, changes):
        return self.invoke(who, 'tasks_update', {'task_id': task['id'], 'changes': changes}, task['project_id'])

    # -- reads ----------------------------------------------------------------------------------------------------

    def rows(self, sql, *parameters):
        with self.db.read() as uow:
            return [dict(row) for row in uow.connection.execute(sql, parameters)]


class Caller:
    """The transport's caller for whichever agent a test acts as."""
    scope = 'agent'

    def __init__(self, contexts):
        self.contexts = contexts

    def exposes(self, descriptor):
        return True

    def check_operation(self, canonical_name):
        pass

    def validate_options(self, actor, canonical_name, options):
        pass

    def validate_arguments(self, actor, canonical_name, args):
        pass

    def identity(self, actor):
        return (actor.principal.id,)

    def invocation_context(self, actor, *, canonical_name, options, native_binding=None):
        return replace(self.contexts[actor.principal.id], project_id=options.project_id,
                       review_project_id=options.review_project_id)
