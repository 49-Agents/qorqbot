"""Discovery names round-trip through the deployed MCP read and its authorization boundary."""
import asyncio
from dataclasses import replace
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import InvocationContext, PolicyDecision, Principal
from qorqut_operations.documents.library import SourceLibrary
from qorqut_operations.documents.operations import DocumentSources
from qorqut_operations.documents.store import DocumentStore
from qorqut_operations.records import public_ids
from qorqut_operations.storage.database import Database

from test_mcp_public_ids import transport


class ContextDiscoveryIdsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.db = Database(self.root / 'state.sqlite', assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.project, self.other = (str(uuid4()) for _ in range(3))
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id': self.owner, 'kind': 'human', 'display_name': 'Owner'})
            uow.repository('installation').insert({'id': 'service', 'installation_id': str(uuid4()),
                                                    'owner_principal_id': self.owner})
            for identity, slug in ((self.project, 'one'), (self.other, 'two')):
                uow.repository('projects').insert({'id': identity, 'name': slug, 'slug': slug, 'workspace': slug})
        self.context = InvocationContext(Principal(self.owner, 'human'), source='dashboard',
            allowed_project_ids=frozenset({self.project}), global_capabilities=frozenset({'read_global_context'}))
        self.denied = set()
        policy = NS(resolve=lambda ctx, descriptor, targets, uow: PolicyDecision(
            'deny' if descriptor.name in self.denied else 'allow', 'test'))
        self.registry = OperationRegistry()
        self.app = Application(self.db, self.registry, policy=policy)
        store = DocumentStore(self.db, operations_root=self.root, document_root=lambda project, path: self.root)
        self.sources = DocumentSources(store, SourceLibrary(store))
        for name in ('context_get', 'context_list', 'context_search'):
            self.registry.register(self.sources.descriptors[name])
        self.registry.freeze()
        self.client = transport(self.db, self.registry, self.app, self.context)
        self.actor = NS(principal=NS(id=self.owner, kind='human'))

    def document(self, project, identity=None, *, body=None, kind='context_note', alias=None, alias_kind='record'):
        identity = identity or str(uuid4())
        body = body or ('Needle source. αβγ\n' * 35)
        relative = 'context/' + str(uuid4()) + '.md'
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body.encode())
        with self.db.transaction() as uow:
            uow.repository('documents', project_id=project).insert({
                'id': identity, 'namespace': 'project:' + project if project else 'global', 'kind': kind,
                'path': relative, 'content_hash': hashlib.sha256(body.encode()).hexdigest(),
                'metadata_json': {'title': 'Needle source'}})
            if alias:
                public_ids.register(uow.connection, alias_kind, identity, alias)
        return identity, path, body

    def call(self, name, args):
        return asyncio.run(self.client._single_result(name, args, self.actor))

    def ok(self, name, args):
        result = self.call(name, args)
        self.assertEqual(result['status'], 'ok', result)
        return result['data']

    def refused(self, name, args, code):
        result = self.call(name, args)
        self.assertEqual((result['status'], result['error']['code']), ('error', code), result)

    def test_discovered_names_page_exactly_in_project_and_shared_scopes(self):
        for project, scope in ((self.project, 'project'), (None, 'shared')):
            with self.subTest(scope=scope):
                identity, _, body = self.document(project)
                base = {'scope': scope, **({'project_id': project} if project else {})}
                listed = self.ok('context_list', base)
                found = self.ok('context_search', {**base, 'query': 'Needle'})
                self.assertTrue(found['complete'], found)
                shown = next(item['id'] for item in listed['items'] if item['scope'] == scope)
                self.assertIn(shown, [item['id'] for item in found['items']])
                self.assertNotEqual(identity, shown)
                page = self.ok('context_get', {**base, 'document_id': shown, 'max_chars': 100})
                pieces, offset = [page['document']['body']], 0
                digest = page['document']['content_hash']
                while page['next_cursor']:
                    offset += len(pieces[-1])
                    # The cursor works when switching between the full ID and the presented name.
                    doc_id = identity if len(pieces) % 2 else shown.upper()
                    page = self.ok('context_get', {**base, 'document_id': doc_id, 'max_chars': 100,
                                                   'cursor': page['next_cursor']})
                    self.assertEqual((page['document']['character_offset'], page['document']['content_hash']),
                                     (offset, digest))
                    pieces.append(page['document']['body'])
                self.assertEqual(''.join(pieces), body)

    def test_cut_page_retries_from_same_position_and_last_uuid_is_literal_text(self):
        original = '😀' * 6000 + str(uuid4())
        self.document(None, alias='dcs234', body=original)
        args = {'scope': 'shared', 'document_id': 'dcs234'}
        cut = self.call('context_get', args)
        self.assertIn('same input cursor', cut['result_cut']['note'])
        self.assertIn('max_chars', cut['result_cut']['narrow_with'])
        pieces = []
        while True:
            result = self.call('context_get', {**args, 'max_chars': 2000})
            self.assertNotIn('result_cut', result)
            page = result['data']
            pieces.append(page['document']['body'])
            if not page['next_cursor']:
                break
            args['cursor'] = page['next_cursor']
        self.assertEqual(''.join(pieces), original)

    def test_collisions_are_refused_and_literals_and_wrong_kinds_are_preserved(self):
        literal, _, _ = self.document(None, 'abc234')
        other, _, _ = self.document(None, alias='abc234')
        base = {'scope': 'shared'}
        self.refused('context_get', {**base, 'document_id': 'abc234'}, 'not_found')
        self.assertEqual(self.ok('context_get', {**base, 'document_id': other})['document']['body'], 'Needle source. αβγ\n' * 35)
        wrong, _, _ = self.document(None, alias='def234', alias_kind='task')
        self.refused('context_get', {**base, 'document_id': 'def234'}, 'not_found')
        self.assertTrue(self.ok('context_get', {**base, 'document_id': wrong})['complete'])
        # A literal remains readable if the matching registry row is a different type.
        legacy, _, _ = self.document(None, 'def234')
        self.assertTrue(self.ok('context_get', {**base, 'document_id': legacy})['complete'])
        # A public name outside the selected scope cannot shadow an authorized literal.
        self.document(None, 'mnp234')
        self.document(self.project, alias='mnp234')
        self.assertTrue(self.ok('context_get', {**base, 'document_id': 'mnp234'})['complete'])
        self.document(None, alias='qrs23')
        self.assertTrue(self.ok('context_get', {**base, 'document_id': 'QRS23'})['complete'])

    def test_literal_read_without_host_registry(self):
        self.document(None, 'legacy')
        with self.db.read() as uow:
            class StandaloneUnit:
                database = NS(assembly=NS(tables={name: spec for name, spec in uow.database.assembly.tables.items()
                                                   if name != 'public_ids'}))

                def __getattr__(self, name):
                    return getattr(uow, name)

            result = self.sources.library.read('context_get', self.context,
                                               {'scope': 'shared', 'document_id': 'legacy'}, StandaloneUnit())
        self.assertTrue(result['complete'])

    def test_scope_denial_and_changed_body_cursors(self):
        identity, path, _ = self.document(self.project, alias='ghj234')
        self.refused('context_get', {'scope': 'shared', 'document_id': 'ghj234'}, 'not_found')
        self.document(self.other, alias='jkm234')
        self.refused('context_get', {'scope': 'project', 'project_id': self.project, 'document_id': 'jkm234'}, 'not_found')
        args = {'scope': 'project', 'project_id': self.project, 'document_id': 'ghj234', 'max_chars': 100}
        page = self.ok('context_get', args)
        other, _, _ = self.document(self.project, alias='pqr234')
        self.refused('context_get', {**args, 'document_id': other, 'cursor': page['next_cursor']}, 'validation_error')
        self.denied.add('context_get')
        self.refused('context_get', {**args, 'cursor': page['next_cursor']}, 'policy_denied')
        self.denied.clear()
        path.write_text('Changed content.\n' * 40, encoding='utf-8')
        self.refused('context_get', {**args, 'document_id': identity, 'cursor': page['next_cursor']}, 'validation_error')
        self.client.caller.context = replace(self.context, global_capabilities=frozenset())
        self.refused('context_get', {'scope': 'shared', 'document_id': 'ghj234'}, 'forbidden')
