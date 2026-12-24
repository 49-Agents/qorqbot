"""The Journal navigation's pages: the server's own order, a cursor, and a page read by id."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest

from starlette.requests import Request

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut.transport.compatibility import DashboardCompatibility
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, new_id
from qorqut_operations.documents.library import SourceLibrary
from qorqut_operations.documents.operations import DocumentSources
from qorqut_operations.documents.serialization import document_bytes
from qorqut_operations.documents.store import DocumentStore
from qorqut_operations.storage.database import Database

# Pinned first, then the newest edit, ties by id: two pinned pages (newest first), then b, c and d (edited at
# the same instant, so their ids decide), then e and g.
NOTES = [
    ("a pinned", "2026-01-01T00:00:00Z", True),
    ("b newest", "2026-06-01T00:00:00Z", False),
    ("c same day", "2026-05-01T00:00:00Z", False),
    ("d same day", "2026-05-01T00:00:00Z", False),
    ("e older", "2025-12-01T00:00:00Z", False),
    ("f pinned old", "2025-01-01T00:00:00Z", True),
    ("g oldest", "2024-01-01T00:00:00Z", False),
]


class JournalPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.root = Path(cls.temp.name).resolve()
        cls.database = Database(cls.root / 'operations.sqlite', assembly=host_assembly(ChangeFeed()))
        cls.database.initialize_target()
        cls.owner_id, cls.project_id = new_id(), new_id()
        cls.owner = InvocationContext(Principal(cls.owner_id, 'human'), source='dashboard',
            global_capabilities={'read_global_context'})
        cls.project = InvocationContext(Principal(cls.owner_id, 'human'), source='dashboard',
            project_id=cls.project_id, allowed_project_ids={cls.project_id})
        cls.store = DocumentStore(cls.database, operations_root=cls.root, document_root=lambda project, path: cls.root)
        cls.sources = DocumentSources(cls.store, SourceLibrary(cls.store))
        cls.titles = {}
        with cls.database.transaction() as uow:
            uow.repository('principals').insert({'id': cls.owner_id, 'kind': 'human', 'display_name': 'Owner'})
            uow.repository('installation').insert({'id': 'service', 'installation_id': new_id(), 'owner_principal_id': cls.owner_id})
            uow.repository('projects').insert({'id': cls.project_id, 'slug': 'project', 'name': 'Project',
                'workspace': str(cls.root / 'project')})
            for title, updated, pinned in NOTES:
                metadata = {'title': title, 'updated': updated}
                if pinned:
                    metadata['pinned'] = True
                cls.titles[cls.add_document(uow, 'global_note', metadata)] = title
            cls.project_note = cls.add_document(uow, 'project_owned_note',
                {'title': 'Project plan', 'author_id': cls.owner_id, 'updated': '2026-07-01T00:00:00Z'},
                project_id=cls.project_id)
        cls.compat = DashboardCompatibility(SimpleNamespace(database=cls.database, changes=None,
            domains=SimpleNamespace(documents=SimpleNamespace(source_filing=lambda *args: None))), local_files=object())
        # The one method the real adapter also delegates to the operation: the whole list, as it reads it today.
        cls.compat.collection = lambda context, operation, arguments=None: cls.collection(context, operation, arguments)

    @classmethod
    def add_document(cls, uow, kind, metadata, *, project_id=None):
        identity = new_id()
        path = f'{identity}.md'
        (cls.root / path).write_bytes(document_bytes(metadata, 'A thought to keep.'))
        uow.repository('documents', project_id=project_id).insert({'id': identity, 'kind': kind, 'path': path,
            'namespace': project_id or 'global', 'metadata_json': metadata, 'content_hash': 'saved-hash',
            'archived': 0, 'owning_agent_id': None})
        return identity

    @classmethod
    def collection(cls, context, operation, arguments=None):
        with cls.database.read() as uow:
            return cls.sources.read(operation, context, {'limit': 200, **(arguments or {})}, uow)['items']

    @classmethod
    def tearDownClass(cls):
        cls.database.close()
        cls.temp.cleanup()

    def page(self, query='', context=None, project=None, tail=('notes',)):
        request = Request({'type': 'http', 'method': 'GET', 'path': '/api/root/notes',
            'query_string': query.encode(), 'headers': []})
        return json.loads(self.compat.project_get(request, context or self.owner, project, list(tail)).body)

    def expected_order(self):
        """Pinned first, then the newest edit, ties by id -- the order the navigation shows."""
        rows = {row['id']: row for row in self.collection(self.owner, 'notes_list')}
        ordered = sorted(rows)
        ordered.sort(key=lambda identity: str(rows[identity]['metadata'].get('updated') or ''), reverse=True)
        ordered.sort(key=lambda identity: not rows[identity]['metadata'].get('pinned'))
        return ordered

    def test_a_page_has_the_shape_and_the_navigation_order(self):
        data = self.page('limit=3')
        self.assertEqual(set(data), {'items', 'next_cursor', 'total'})
        self.assertEqual(data['total'], len(NOTES))
        self.assertEqual(len(data['items']), 3)
        self.assertTrue(data['next_cursor'])
        self.assertEqual([row['title'] for row in data['items']], ['a pinned', 'f pinned old', 'b newest'])
        self.assertEqual([row['id'] for row in data['items']], self.expected_order()[:3])
        # A list row, not a bare document: the dashboard reads exactly what its list held.
        for row in data['items']:
            for key in ('id', 'title', 'content', 'revision', 'content_hash', 'createdAt', 'updatedAt', 'pinned', 'statuses'):
                self.assertIn(key, row)

    def test_the_cursor_continues_without_gaps_or_repeats(self):
        wanted = self.expected_order()
        collected, cursor, pages = [], None, 0
        while True:
            data = self.page('limit=2' + (f'&cursor={cursor}' if cursor else ''))
            pages += 1
            self.assertLessEqual(len(data['items']), 2)
            collected.extend(row['id'] for row in data['items'])
            cursor = data['next_cursor']
            if not cursor:
                break
            self.assertLess(pages, 10, 'the cursor never reached the end')
        self.assertEqual(collected, wanted)
        self.assertEqual(len(collected), len(set(collected)), 'a row repeated across pages')
        self.assertEqual(pages, 4)
        # The two pages edited at the same instant stay adjacent, in id order, across a page boundary.
        same_day = [wanted.index(identity) for identity in wanted if self.titles[identity] in ('c same day', 'd same day')]
        self.assertEqual(len(same_day), 2)
        self.assertEqual(same_day[1], same_day[0] + 1)
        self.assertLess(wanted[same_day[0]], wanted[same_day[1]])

    def test_a_bad_cursor_is_refused(self):
        for cursor in ('not-a-cursor', '###'):
            with self.assertRaises(DomainError) as refused:
                self.page(f'limit=2&cursor={cursor}')
            self.assertEqual(refused.exception.code, 'validation_error')
        for limit in ('0', '101', 'oops'):
            with self.assertRaises(DomainError) as refused:
                self.page(f'limit={limit}')
            self.assertEqual(refused.exception.code, 'validation_error')

    def test_without_a_limit_the_response_is_still_the_bare_array(self):
        data = self.page('')
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), len(NOTES))
        self.assertEqual(set(data[0]), set(self.page('limit=1')['items'][0]))

    def test_one_page_is_read_by_id_in_both_scopes(self):
        listed = self.page('limit=100')['items']
        identity = listed[-1]['id']
        self.assertEqual(self.page('', tail=('notes', identity)), listed[-1])
        with self.assertRaises(DomainError) as refused:
            self.page('', tail=('notes', new_id()))
        self.assertEqual(refused.exception.code, 'not_found')
        # A page of another scope is not found through the root route, and a project page needs its target.
        with self.assertRaises(DomainError) as refused:
            self.page('', tail=('notes', self.project_note))
        self.assertEqual(refused.exception.code, 'not_found')
        project = self.page(f'target_project_id={self.project_id}', self.project, 'project', ('notes', self.project_note))
        self.assertEqual(project['id'], self.project_note)
        self.assertEqual(project['title'], 'Project plan')
        with self.assertRaises(DomainError) as refused:
            self.page('', self.project, 'project', ('notes', self.project_note))
        self.assertEqual(refused.exception.code, 'validation_error')
        self.assertNotIn(self.project_note, [row['id'] for row in listed])


if __name__ == '__main__':
    unittest.main()