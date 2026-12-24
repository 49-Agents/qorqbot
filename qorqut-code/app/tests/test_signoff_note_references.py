"""A Task note may cite a Signoff the caller can read in any review scope: its own, Global, or another project.

The reference resolves through the real neutral item lookup and the real Signoff service, so the scope rule is the
Signoff domain's own (``signoffs_get``'s authority and visibility), and a Signoff the caller cannot read keeps the
error a reference to a missing record always had."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from qorqut.composition.assembly import host_assembly
from qorqut.domains.items.lookup import HostLookup
from qorqut.domains.items.resources import build_related
from qorqut.service.changes import ChangeFeed
from qorqut.signoffs.ports import HostExecution, HostInputSources, HostPeers, HostReferences, HostTasks
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import InvocationContext, PolicyDecision, Principal, new_id, plain
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.records.lookup import RecordItems
from qorqut_operations.records.vocabulary import ITEM_TYPES, RESOURCE_TYPES
from qorqut_operations.roles import LEARNING_APPLIER_ROLE
from qorqut_operations.signoffs import ABSENT, SignoffPorts
from qorqut_operations.signoffs.service import SignoffService
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.tasks import TaskOperations
from qorqut_operations.tasks.ports import TaskPorts

STAMP = '2026-11-10T12:00:00Z'
MISSING = 'Context item does not exist in this project'
FORM = {'title': 'Choose a date', 'explanation': 'Which date works?', 'kind': 'question', 'selection_mode': 'none',
        'notes_required': True}


class Policy:
    """Allow everything, except what a test lists: ``{(principal, project_id, operation): mode}``."""

    def __init__(self):
        self.modes = {}

    def resolve(self, context, descriptor, targets, uow):
        mode = self.modes.get((context.principal_id, context.project_id, descriptor.name), 'allow')
        return PolicyDecision(mode, 'test', {'global_capability': descriptor.global_capability}
                              if descriptor.global_capability else {})


def noop(*args, **kwargs):
    return None


class SignoffNoteReferenceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.db = Database(root / 'operations.sqlite3', assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.agent = str(uuid4()), str(uuid4())
        # Alpha and Beta are the agent's projects; Gamma exists but is outside its reach.
        self.alpha, self.beta, self.gamma = sorted(str(uuid4()) for _ in range(3))
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=self.owner, kind='human', display_name='Owner',
                active=1, created_at=STAMP, updated_at=STAMP))
            uow.repository('installation').insert(dict(id='service', installation_id=str(uuid4()),
                owner_principal_id=self.owner, created_at=STAMP, updated_at=STAMP))
            uow.repository('principals').insert(dict(id=self.agent, kind='agent', display_name='Ordubashy',
                active=1, created_at=STAMP, updated_at=STAMP))
            uow.repository('agent_profiles', project_id=None).insert(dict(agent_id=self.agent, principal_id=self.agent,
                name='ordubashy', workspace='/tmp/ordubashy', status='active',
                profile_json={'status': 'active', 'role': {'id': LEARNING_APPLIER_ROLE}, 'scope': {
                    'kind': 'ecosystem', 'project_id': None, 'global_capabilities': ['read_global_context']}},
                created_at=STAMP, updated_at=STAMP))
            for project, name in ((self.alpha, 'Alpha'), (self.beta, 'Beta'), (self.gamma, 'Gamma')):
                uow.repository('projects').insert({'id': project, 'slug': name.lower(), 'name': name,
                                                     'workspace': name.lower()})
        self.owner_ctx = InvocationContext(Principal(self.owner, 'human'), source='dashboard',
            allowed_project_ids={self.alpha, self.beta, self.gamma}, global_capabilities={'read_global_context'})
        # A registered global agent over MCP: Alpha and Beta are in its reach, Gamma is not.
        self.agent_ctx = InvocationContext(Principal(self.agent, 'agent'), allowed_project_ids={self.alpha, self.beta},
                                           global_capabilities={'read_global_context'}, profile_revision=1, source='mcp')
        self.policy = Policy()
        self.signoffs = SignoffService(self.db, SignoffPorts(execution=HostExecution(), peers=HostPeers(),
            tasks=HostTasks(), references=HostReferences(), platform=ABSENT, email=ABSENT, management=ABSENT,
            focus=ABSENT, sources=HostInputSources()), locks=LockPaths.under(root / 'locks'))
        self.registry = OperationRegistry()
        self.app = Application(self.db, self.registry, policy=self.policy, signoffs=self.signoffs)
        self.signoffs.bind(self.app)
        documents = NS(store=NS(get=noop, view=noop, file_ref=noop))
        items = ItemResolver(self.app, [ItemContribution('host-items', ITEM_TYPES, RecordItems(
            self.app, documents, build_related(self.app, documents), RESOURCE_TYPES, HostLookup()))],
            candidates=NS(candidates=lambda *a, **k: ()))
        self.tasks = TaskOperations(self.app, items, ports=TaskPorts(
            assignees=NS(protect=noop, owner_directed=lambda *a: False, worker_excluded=lambda *a: False),
            references=NS(types=('signoff', 'task'), host_types=(), resolve=noop, derived=noop),
            routing=NS(routes=lambda *a: ((), ()), snooze_routes=lambda *a: ())))
        for contribution in (self.signoffs.contribution(), self.tasks.contribution()):
            for entry in contribution.entries:
                self.registry.declare(entry)
            for descriptor in contribution.descriptors:
                self.registry.register(descriptor)
        self.registry.freeze()

    # -- helpers ---------------------------------------------------------------------------------------------------

    def call(self, operation, arguments, ctx=None, **options):
        if self.registry.get(operation).effect_kind != 'read':
            options.setdefault('idempotency_key', str(uuid4()))
        return self.app.invoke(ctx or self.agent_ctx, operation, arguments, options)

    def task(self, project, title):
        arguments = {'title': title, **({'scope': 'global'} if project is None else {})}
        created = self.call('tasks_create', arguments, project_id=project)
        self.assertEqual(created.status, 'ok', created.to_dict())
        return created.data['task']

    def ask(self, project, ctx=None):
        """A pending input request reviewed in this project (``None`` is Global)."""
        arguments = {'request_key': new_id(), 'form': FORM, **({'scope': 'global'} if project is None else {})}
        created = self.call('signoffs_input_create', arguments, ctx, **({} if project is None else {'project_id': project}))
        self.assertEqual(created.status, 'ok', created.to_dict())
        return created.data['signoff']

    def note(self, operation, task, signoff, project):
        arguments = {'task_id': task['id'], 'note_refs': [{'type': 'signoff', 'id': signoff['id']}],
                     **({'text': 'See the question'} if operation == 'tasks_comment' else {'result': 'Agreed'})}
        return self.call(operation, arguments, project_id=project)

    def shown_refs(self, task_id, task_project):
        """Every reference a note of the Task shows, as the reader sees it."""
        read = self.call('tasks_get', {'task_id': task_id}, project_id=task_project)
        self.assertEqual(read.status, 'ok', read.to_dict())
        return [ref for note in read.data['task']['notes'] for ref in plain(note['refs'])]

    def refused(self, result):
        self.assertEqual((result.status, result.error['code'], result.error['message']), ('error', 'not_found', MISSING),
                         result.to_dict())

    # -- the approved behaviour -------------------------------------------------------------------------------------

    def test_a_note_cites_a_signoff_of_another_project_or_of_global(self):
        in_alpha, in_beta, in_global = self.ask(self.alpha), self.ask(self.beta), self.ask(None)
        task = self.task(self.alpha, 'Book the room')
        for signoff in (in_beta, in_global):
            for operation in ('tasks_comment', 'tasks_complete'):
                with self.subTest(operation=operation, scope=signoff['review_project_id']):
                    result = self.note(operation, task, signoff, self.alpha)
                    self.assertEqual(result.status, 'ok', result.to_dict())
                    self.assertIn({'id': signoff['id'], 'type': 'signoff', 'label': 'Choose a date', 'state': 'pending'},
                                  self.shown_refs(task['id'], self.alpha))
        # The Task's own project still resolves exactly as before, and so does a note on a Global Task.
        general = self.task(None, 'Ecosystem work')
        for task_id, project, signoff in ((task['id'], self.alpha, in_alpha), (general['id'], None, in_alpha)):
            self.assertEqual(self.note('tasks_comment', {'id': task_id}, signoff, project).status, 'ok')
        self.assertEqual(self.shown_refs(general['id'], None)[0]['state'], 'pending')

    def test_a_signoff_the_caller_cannot_read_is_refused_as_missing(self):
        outside = self.ask(self.gamma, ctx=self.owner_ctx)
        denied = self.ask(self.beta)
        self.policy.modes[(self.agent, self.beta, 'signoffs_get')] = 'deny'
        task = self.task(self.alpha, 'Book the room')
        for signoff in (outside, denied, {'id': new_id()}):
            with self.subTest(signoff=signoff['id']):
                self.refused(self.note('tasks_comment', task, signoff, self.alpha))

    def test_other_reference_types_keep_their_scope(self):
        other = self.task(self.beta, 'Beta work')
        result = self.call('tasks_comment', {'task_id': self.task(self.alpha, 'Book the room')['id'],
                                             'text': 'See the other task',
                                             'note_refs': [{'type': 'task', 'id': other['id']}]}, project_id=self.alpha)
        self.refused(result)
        same = self.task(self.alpha, 'Alpha follow-up')
        self.assertEqual(self.call('tasks_comment', {'task_id': self.task(self.alpha, 'Alpha work')['id'],
                                                     'text': 'See the follow-up',
                                                     'note_refs': [{'type': 'task', 'id': same['id']}]},
                                   project_id=self.alpha).status, 'ok')


if __name__ == '__main__':
    import unittest
    unittest.main()