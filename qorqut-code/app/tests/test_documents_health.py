"""documents_health: the read-only drift report between the managed note folders and the document ledger.

Three drifts are counted with bounded example paths: unregistered ``.md`` under an active project's own ``notes/``,
registered text documents whose file no longer hashes to the recorded ``content_hash``, and unregistered ``.md`` under
current global agents' own ``notes/``. Only the owner and the configured coordinator may read it; nothing is written."""
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
from tempfile import TemporaryDirectory
import unittest

from qorqut.composition.assembly import host_assembly
from qorqut.domains.documents_health import DocumentsHealth
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, PolicyDecision, new_id
from qorqut_operations.storage.database import Database

STAMP = '2026-12-11T09:00:00Z'
STABLE = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)


class HealthFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.root = Path(cls.temp.name).resolve()
        cls.instance = cls.root / 'instance'
        cls.operations = cls.instance / 'operations'
        cls.database = Database(cls.root / 'operations.sqlite', assembly=host_assembly(ChangeFeed()))
        cls.database.initialize_target()
        cls.owner_id, cls.agent_id, cls.second_agent, cls.retired_agent = new_id(), new_id(), new_id(), new_id()
        cls.alpha, cls.beta = new_id(), new_id()
        cls.paths = InstancePaths(cls.instance, {})
        cls.health = DocumentsHealth(cls.paths, clock=lambda: STABLE)
        cls.registered = {}
        with cls.database.transaction() as uow:
            uow.repository('principals').insert({'id': cls.owner_id, 'kind': 'human', 'display_name': 'Owner', 'active': 1})
            uow.repository('principals').insert({'id': cls.agent_id, 'kind': 'agent', 'display_name': 'Compass', 'active': 1})
            uow.repository('principals').insert({'id': cls.second_agent, 'kind': 'agent', 'display_name': 'Lens', 'active': 1})
            uow.repository('principals').insert({'id': cls.retired_agent, 'kind': 'agent', 'display_name': 'Old', 'active': 0})
            uow.repository('installation').insert({'id': 'service', 'installation_id': new_id(),
                                                   'owner_principal_id': cls.owner_id})
            uow.repository('projects').insert({'id': cls.alpha, 'name': 'Alpha', 'slug': 'alpha',
                                               'workspace': str(cls.operations / 'projects' / 'alpha')})
            uow.repository('projects').insert({'id': cls.beta, 'name': 'Beta', 'slug': 'beta',
                                               'workspace': str(cls.operations / 'projects' / 'beta'),
                                               'archived_at': '2026-11-01T00:00:00Z'})
            for agent, role in ((cls.agent_id, 'global-worker'), (cls.second_agent, 'global-worker'),
                                (cls.retired_agent, 'global-worker')):
                uow.repository('agent_profiles', project_id=None).insert({'agent_id': agent, 'principal_id': agent,
                    'name': agent, 'workspace': str(cls.operations / 'agents' / agent), 'status': 'active',
                    'profile_json': {'status': 'active', 'role': {'id': role},
                                     'scope': {'kind': 'ecosystem', 'global_capabilities': []}}})
            # A current global the installation names as its coordinator.
            cls.coordinator = new_id()
            uow.repository('principals').insert({'id': cls.coordinator, 'kind': 'agent', 'display_name': 'Ordubashy', 'active': 1})
            uow.repository('agent_profiles', project_id=None).insert({'agent_id': cls.coordinator,
                'principal_id': cls.coordinator, 'name': 'coordinator',
                'workspace': str(cls.operations / 'agents' / cls.coordinator), 'status': 'active',
                'profile_json': {'status': 'active', 'role': {'id': 'ordubashy'},
                                 'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
            uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'", (cls.coordinator,))
            # Alpha's notes: an untouched registered note, one changed on disk, one whose file is gone, an archived
            # row whose file changed, a row mid-application, a binary asset, and unregistered files.
            notes = cls.operations / 'projects' / 'alpha' / 'notes'
            for name, text in (('kept.md', '# Kept'), ('changed.md', '# Rewritten on disk'),
                               ('archived.md', '# Archived but edited'), ('applying.md', '# Mid-application')):
                (notes / name).parent.mkdir(parents=True, exist_ok=True)
                (notes / name).write_text(text + '\n')
            (notes / 'orphan.md').write_text('# An unregistered note\n')
            (notes / 'sub').mkdir(exist_ok=True)
            (notes / 'sub' / 'deep.md').write_text('# A nested unregistered note\n')
            (notes / 'data.json').write_text('{"not": "a note"}')
            (cls.operations / 'projects' / 'alpha' / 'assets').mkdir(parents=True, exist_ok=True)
            (cls.operations / 'projects' / 'alpha' / 'assets' / 'logo.png').write_bytes(b'\x89PNG not the stored hash')
            for index in range(3, 28):
                (notes / f'extra-{index:02d}.md').write_text(f'# Extra note {index}\n')
            cls.registered['kept'] = cls.document(uow, cls.alpha, 'notes/kept.md', 'project_owned_note')
            cls.registered['changed'] = cls.document(uow, cls.alpha, 'notes/changed.md', 'project_owned_note',
                                                     content_hash='sha256:' + '0' * 64)
            cls.registered['gone'] = cls.document(uow, cls.alpha, 'notes/gone.md', 'project_owned_note',
                                                  file=None, content_hash='sha256:' + '1' * 64)
            cls.registered['archived'] = cls.document(uow, cls.alpha, 'notes/archived.md', 'project_owned_note',
                                                      archived=1, content_hash='sha256:' + '2' * 64)
            cls.registered['applying'] = cls.document(uow, cls.alpha, 'notes/applying.md', 'project_owned_note',
                                                      availability='applying', content_hash='sha256:' + '3' * 64)
            cls.document(uow, cls.alpha, 'assets/logo.png', 'asset', content_hash='sha256:' + '4' * 64)
            # Beta is archived: its unregistered note is not current work.
            (cls.operations / 'projects' / 'beta' / 'notes').mkdir(parents=True, exist_ok=True)
            (cls.operations / 'projects' / 'beta' / 'notes' / 'ghost.md').write_text('# An archived project note\n')
            # Agents' own notes: one unregistered, one already registered, and a retired agent's folder.
            for agent, name in ((cls.agent_id, 'idea.md'), (cls.agent_id, 'registered.md'),
                                (cls.second_agent, 'two.md'), (cls.retired_agent, 'old.md')):
                folder = cls.operations / 'agents' / agent / 'notes'
                folder.mkdir(parents=True, exist_ok=True)
                (folder / name).write_text(f'# {name}\n')
            cls.document(uow, None, f'agents/{cls.agent_id}/notes/registered.md', 'agent_note',
                         agent_id=cls.agent_id)

    @classmethod
    def document(cls, uow, project_id, path, kind, *, file=True, content_hash=None, archived=0,
                 availability='ready', agent_id=None):
        identity = new_id()
        base = cls.operations if project_id is None else cls.operations / 'projects' / 'alpha'
        data = (base / path) if file else None
        digest = content_hash or ('sha256:' + hashlib.sha256(data.read_bytes()).hexdigest() if data else None)
        uow.connection.execute(
            'INSERT INTO documents(id,project_id,namespace,kind,path,content_hash,metadata_json,availability,'
            'archived,owning_agent_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (identity, project_id, project_id or 'global', kind, path, digest, '{}', availability, archived,
             agent_id, STAMP, STAMP))
        return identity

    @classmethod
    def tearDownClass(cls):
        cls.database.close()
        cls.temp.cleanup()

    def report(self):
        with self.database.read() as uow:
            return self.health.read(InvocationContext(Principal(self.owner_id, 'human'), source='dashboard',
                                                      global_capabilities={'read_global_context'}), {}, None, uow)


class DocumentHealthTests(HealthFixture):
    def test_unregistered_notes_are_counted_with_bounded_paths(self):
        found = self.report()['projects'][self.alpha]['unregistered_notes']
        # Twenty-five extra files, the orphan and the nested one: the count is whole, the example list is bounded.
        self.assertEqual(found['count'], 27)
        self.assertEqual(len(found['paths']), 20)
        self.assertEqual(found['paths'], sorted(found['paths']))
        self.assertTrue(all(path.startswith('notes/') for path in found['paths']))
        self.assertNotIn('notes/kept.md', found['paths'])
        self.assertNotIn('notes/archived.md', found['paths'])
        self.assertNotIn('notes/data.json', found['paths'])

    def test_stale_registered_counts_files_that_differ_from_the_recorded_hash(self):
        found = self.report()['projects'][self.alpha]['stale_registered']
        self.assertEqual(found['paths'], ['notes/changed.md', 'notes/gone.md'])
        self.assertEqual(found['count'], 2)
        self.assertNotIn('notes/applying.md', found['paths'])
        self.assertNotIn('assets/logo.png', found['paths'])

    def test_archived_projects_are_left_out(self):
        report = self.report()
        self.assertNotIn(self.beta, report['projects'])
        self.assertEqual(report['totals']['active_projects'], 1)

    def test_agent_workspace_notes_are_counted_by_operations_relative_path(self):
        found = self.report()['agent_workspace_notes']
        self.assertEqual(found['count'], 2)
        self.assertEqual(found['paths'], sorted([f'agents/{self.agent_id}/notes/idea.md',
                                                 f'agents/{self.second_agent}/notes/two.md']))
        self.assertEqual(found['by_agent'], {self.agent_id: {'name': 'Compass', 'count': 1},
                                             self.second_agent: {'name': 'Lens', 'count': 1}})
        self.assertNotIn(f'agents/{self.retired_agent}/notes/old.md', found['paths'])

    def test_the_report_is_bounded_and_summarizes_the_non_zero_counts(self):
        report = self.report()
        self.assertEqual(report['as_of'], '2026-12-11T09:00:00.000000Z')
        self.assertEqual(report['totals'], {'active_projects': 1, 'unregistered_notes': 27, 'stale_registered': 2,
                                            'agent_workspace_notes': 2})
        self.assertEqual(report['summary'], ['Alpha: 27 unregistered .md in the project\'s notes/',
                                             'Alpha: 2 registered text documents whose file no longer matches the recorded hash',
                                             '2 unregistered .md in agents\' own notes/'])


class DocumentHealthAccessTests(HealthFixture):
    def call(self, principal_id, kind='human'):
        with self.database.read() as uow:
            return self.health.read(InvocationContext(Principal(principal_id, kind), source='dashboard',
                                                      global_capabilities={'read_global_context'}), {}, None, uow)

    def test_only_the_owner_and_the_configured_coordinator_may_read_it(self):
        self.assertIn('projects', self.call(self.owner_id))
        self.assertIn('projects', self.call(self.coordinator, kind='agent'))
        with self.assertRaises(DomainError) as raised:
            self.call(self.agent_id, kind='agent')
        self.assertEqual(raised.exception.code, 'forbidden')
        with self.assertRaises(DomainError) as raised:
            self.call(new_id())
        self.assertEqual(raised.exception.code, 'forbidden')


class DocumentHealthOperationTests(HealthFixture):
    """The registered descriptor: a Global read the owner reaches through the application."""

    def setUp(self):
        self.registry = OperationRegistry(())
        self.app = Application(self.database, self.registry, policy=type('Policy', (), {
            'resolve': lambda _, ctx, descriptor, *args, **kwargs: PolicyDecision('allow', 'test')})())
        DocumentsHealth(self.paths, clock=lambda: STABLE).register(self.registry)

    def test_the_owner_invokes_it_as_a_global_read(self):
        context = InvocationContext(Principal(self.owner_id, 'human'), source='dashboard',
                                    global_capabilities={'read_global_context'})
        result = self.app.invoke(context, 'documents_health', {})
        self.assertEqual(result.status, 'ok', result.error)
        self.assertEqual(result.data['totals']['stale_registered'], 2)

    def test_a_caller_without_the_global_capability_is_refused(self):
        context = InvocationContext(Principal(self.owner_id, 'human'), source='dashboard')
        result = self.app.invoke(context, 'documents_health', {})
        self.assertEqual(result.status, 'error')
        self.assertEqual(result.error['code'], 'forbidden')


if __name__ == '__main__':
    unittest.main()
