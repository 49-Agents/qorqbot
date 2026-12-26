"""Registering an existing notes file in place: the adoption write, its compare-and-swap and every refusal.

A registered note is a ``documents`` row plus a framed file. ``notes_register`` adopts an existing ``notes/**.md``
of the selected project: the body never changes, the file's own front matter is merged (never dropping a key), the
row is dated from the note's own date, and the write is bound to the bytes the caller observed so a concurrent edit
is refused by the ordinary apply-time compare-and-swap instead of being overwritten."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from unittest import mock
import unittest
from uuid import uuid4

from qorqut.composition.assembly import host_assembly
from qorqut.composition.catalog import builtin_registry
from qorqut.composition.files import FileTargetResolver
from qorqut.composition.locations import document_root
from qorqut.instance_paths import PROJECTS_DIRECTORY, InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut import owner_sessions
from qorqut_operations.application import Application
from qorqut_operations.contracts import (DomainError, InvocationContext, InvocationOptions, PolicyDecision, Principal,
                                         new_id, plain)
from qorqut_operations.documents.library import SourceLibrary
from qorqut_operations.documents.operations import TARGET, DocumentSources
from qorqut_operations.documents.project_notes import KIND as PROJECT_NOTE
from qorqut_operations.documents.serialization import MAX_TEXT_BYTES, split_document
from qorqut_operations.documents.store import DocumentStore
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.executor import PreparedFileExecutor
from qorqut_operations.storage.files import FileApplier
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.storage.receipts import ApplyReceipts

STAMP = '2026-12-11T12:00:00Z'
ROOT_NOTE = b'# Root title\n\nSome text.\n'
LEGAL_NOTE = b'---\ntitle: File title\ntags: [legal]\nkeep: yes\n---\n\n# Contract notes\n\nBody text.\n'


class Policy:
    """Allow everything except what a test lists: ``{(principal, project, operation): mode}``."""

    def __init__(self):
        self.modes = {}

    def resolve(self, ctx, descriptor, targets, uow):
        mode = self.modes.get((ctx.principal_id, ctx.project_id, descriptor.name), 'allow')
        return PolicyDecision(mode, 'test')


class NoteRegisterFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.paths = InstancePaths(self.root, {})
        (self.root / 'operations' / PROJECTS_DIRECTORY).mkdir(parents=True)
        self.db = Database(self.root / 'operations' / 'operations.sqlite3', assembly=host_assembly(ChangeFeed()))
        self.db.initialize_target()
        self.addCleanup(self.db.close)
        self.owner = str(uuid4())
        self.project, self.other, self.child = str(uuid4()), str(uuid4()), str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=self.owner, kind='human', display_name='Owner',
                                                     active=1, created_at=STAMP, updated_at=STAMP))
            uow.repository('installation').insert(dict(id='service', installation_id=str(uuid4()),
                                                       owner_principal_id=self.owner, created_at=STAMP, updated_at=STAMP))
            for project, slug in ((self.project, 'alpha'), (self.other, 'beta')):
                uow.repository('projects').insert({'id': project, 'name': slug.title(), 'slug': slug,
                                                   'workspace': slug})
            # A nested subproject of alpha: its folder sits inside alpha's own folder.
            uow.repository('projects').insert({'id': self.child, 'name': 'Child', 'slug': 'child',
                                               'workspace': 'child', 'parent_id': self.project,
                                               'folder': 'alpha/subprojects/child'})
        self.store = DocumentStore(self.db, operations_root=self.paths.operations,
                                   document_root=lambda project, path: document_root(self.paths, project, path))
        self.sources = DocumentSources(self.store, SourceLibrary(self.store))
        self.registry = builtin_registry()
        self.policy = Policy()
        self.app = Application(self.db, self.registry, policy=self.policy)
        self.sources.register(self.registry, self.app)
        targets = FileTargetResolver(self.store.resolve_file_target)
        self.app.file_executor = PreparedFileExecutor(self.db, FileApplier(self.db, targets.seal(),
                                                                           locks=LockPaths.under(self.root / 'locks')))
        self.ctx = InvocationContext(Principal(self.owner, 'human'), source='dashboard', project_id=self.project,
                                     allowed_project_ids=frozenset({self.project, self.other}))
        self.project_folder = self.paths.operations / PROJECTS_DIRECTORY / 'alpha'
        self.notes = self.project_folder / 'notes'
        self.notes.mkdir(parents=True)

    # -- helpers ---------------------------------------------------------------------------------------------------

    def file(self, path, content=ROOT_NOTE, *, folder=None):
        note = (folder or self.project_folder) / path
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_bytes(content)
        return note

    def invoke(self, operation, args, ctx=None, **options):
        result = self.app.invoke(ctx or self.ctx, operation, args, InvocationOptions(idempotency_key=new_id(), **options))
        value = plain(result)
        self.assertEqual(value['status'], 'ok', value.get('error'))
        return value['data']

    def replay(self, operation, args, key):
        return self.app.invoke(self.ctx, operation, args, InvocationOptions(idempotency_key=key))

    def refusal(self, operation, args, ctx=None, **options):
        result = self.app.invoke(ctx or self.ctx, operation, args, InvocationOptions(idempotency_key=new_id(), **options))
        return plain(result)['error']

    def register(self, path='notes/2026-10-05-root-note.md', content=ROOT_NOTE, **extra):
        self.file(path, content)
        return self.invoke('notes_register', {'path': path, TARGET: self.project, **extra})

    def row(self, identity):
        with self.db.read() as uow:
            return uow.repository('documents', project_id=self.project).get(identity)


class AdoptionWriteTests(NoteRegisterFixture):
    """The store's write path at an existing path, and adopt as the supported alternative."""

    def test_write_without_before_refuses_an_existing_path(self):
        self.file('notes/2026-10-05-brief.md', b'# Brief\n')
        with self.db.read() as uow:
            builder = self.sources.builder('notes_create', self.ctx, {'title': 'Brief', 'body': 'x', TARGET: self.project})
            with self.assertRaises(DomainError) as caught:
                self.store.write(builder, uow, kind=PROJECT_NOTE, path='notes/2026-10-05-brief.md',
                                 body='# Brief\n', metadata={'title': 'Brief'}, project_id=self.project)
        self.assertEqual((caught.exception.code, caught.exception.message),
                         ('revision_conflict', 'Managed document file changed during preparation'))

    def test_adopt_frames_the_file_and_binds_the_write_to_its_current_bytes(self):
        self.file('notes/2026-10-05-brief.md', b'# Brief\n\nText.\n')
        with self.db.read() as uow:
            builder = self.sources.builder('notes_register', self.ctx,
                                           {'path': 'notes/2026-10-05-brief.md', TARGET: self.project})
            identity = self.store.adopt(builder, uow, kind=PROJECT_NOTE, path='notes/2026-10-05-brief.md',
                                        project_id=self.project,
                                        metadata={'title': 'Brief', 'date': '2026-10-05',
                                                  'registered_from_file': True, 'registered_by': self.owner},
                                        body_bytes_observed=b'# Brief\n\nText.\n')
            [file_change] = [change for change in builder.changes if change.kind == 'file']
        self.assertEqual(file_change.action, 'write')
        self.assertEqual(file_change.values['before_hash'],
                         __import__('hashlib').sha256(b'# Brief\n\nText.\n').hexdigest())
        [expected] = [target for target in builder.targets.values()
                      if target.resource.resource_type == 'managed_document_files']
        self.assertTrue(expected.exists)
        self.assertEqual(expected.content_hash, file_change.values['before_hash'])


class NoteRegisterTests(NoteRegisterFixture):
    """The operation: registration in place, the reads and the edit that follow."""

    def test_a_root_level_note_registers_in_place_and_is_read_and_edited_afterwards(self):
        document = self.register()['document']
        self.assertEqual(document['kind'], PROJECT_NOTE)
        self.assertEqual(document['path'], 'notes/2026-10-05-root-note.md')
        self.assertEqual(document['metadata']['title'], 'Root title')
        self.assertEqual(document['metadata']['date'], '2026-10-05')
        self.assertEqual(document['metadata']['registered_from_file'], True)
        self.assertEqual(document['metadata']['registered_by'], self.owner)
        self.assertEqual(document['body'], '# Root title\n\nSome text.\n')
        # The file is framed in place: front matter added, body unchanged.
        framed = (self.notes / '2026-10-05-root-note.md').read_bytes()
        frontmatter, body = split_document(framed)
        self.assertEqual(body, '# Root title\n\nSome text.\n')
        self.assertEqual(frontmatter['title'], 'Root title')
        self.assertEqual(frontmatter['date'], '2026-10-05')
        # The row is dated from the note's own date, so lists sort by it.
        row = self.row(document['id'])
        self.assertEqual(row['created_at'], '2026-10-05T00:00:00Z')
        self.assertEqual(row['namespace'], self.project)
        self.assertEqual(row['content_hash'], document['content_hash'])
        # The result is exactly what notes_get returns afterwards.
        fetched = self.invoke('notes_get', {'document_id': document['id']})['document']
        self.assertEqual(fetched, document)
        listed = self.invoke('notes_list', {TARGET: self.project})['items']
        self.assertIn(document['id'], [item['id'] for item in listed])
        # An ordinary edit works on the registered note.
        updated = self.invoke('notes_update', {'document_id': document['id'], 'body': 'Edited body.\n', TARGET: self.project},
                              expected_revision=1)['document']
        self.assertEqual(updated['revision'], 2)
        fetched = self.invoke('notes_get', {'document_id': document['id']})['document']
        self.assertEqual(fetched['body'], 'Edited body.\n')
        _, body = split_document((self.notes / '2026-10-05-root-note.md').read_bytes())
        self.assertEqual(body, 'Edited body.\n')

    def test_a_subfolder_note_registers_with_stem_title_and_mtime_date(self):
        note = self.file('notes/strategy-notes/plan.md', b'Plan body.\n')
        stamp = datetime(2025, 10, 5, 12, 34, 56, tzinfo=timezone.utc).timestamp()
        note.touch()
        import os
        os.utime(note, (stamp, stamp))
        document = self.invoke('notes_register', {'path': 'notes/strategy-notes/plan.md', TARGET: self.project})['document']
        self.assertEqual(document['metadata']['title'], 'plan')
        self.assertEqual(document['metadata']['date'], '2025-10-05')
        self.assertEqual(self.row(document['id'])['created_at'], '2025-10-05T00:00:00Z')

    def test_existing_front_matter_is_merged_and_never_drops_a_key(self):
        document = self.register('notes/legal/contract-notes.md', LEGAL_NOTE,
                                 title='Arg title', date='2026-02-03')['document']
        self.assertEqual(document['metadata']['title'], 'Arg title')
        self.assertEqual(document['metadata']['date'], '2026-02-03')
        self.assertEqual(document['metadata']['tags'], ['legal'])
        self.assertEqual(document['metadata']['keep'], True)
        self.assertEqual(document['body'], '# Contract notes\n\nBody text.\n')
        frontmatter, body = split_document((self.project_folder / 'notes/legal/contract-notes.md').read_bytes())
        self.assertEqual(frontmatter, document['metadata'])
        self.assertEqual(body, '# Contract notes\n\nBody text.\n')

    def test_front_matter_title_and_date_are_kept_over_derived_guesses(self):
        content = b'---\ntitle: File title\ndate: 2021-06-15\ntags: [legal]\n---\n\n# Contract notes\n\nBody text.\n'
        document = self.register('notes/2026-12-01-contract-notes.md', content)['document']
        # The file's own title and date win over the heading, the filename prefix and the mtime.
        self.assertEqual(document['metadata']['title'], 'File title')
        self.assertEqual(document['metadata']['date'], '2021-06-15')
        self.assertEqual(self.row(document['id'])['created_at'], '2021-06-15T00:00:00Z')
        self.assertEqual(document['metadata']['tags'], ['legal'])
        frontmatter, _ = split_document((self.project_folder / 'notes/2026-12-01-contract-notes.md').read_bytes())
        self.assertEqual((frontmatter['title'], frontmatter['date']), ('File title', '2021-06-15'))
        # Per field: an explicit title argument wins while the file's own date is still kept.
        document = self.register('notes/legal/contract-notes.md', content, title='Arg title')['document']
        self.assertEqual(document['metadata']['title'], 'Arg title')
        self.assertEqual(document['metadata']['date'], '2021-06-15')
        self.assertEqual(self.row(document['id'])['created_at'], '2021-06-15T00:00:00Z')

    def test_a_registered_path_is_answered_by_a_replay(self):
        self.file('notes/2026-10-05-root-note.md')
        key = new_id()
        first = self.replay('notes_register', {'path': 'notes/2026-10-05-root-note.md', TARGET: self.project}, key)
        again = self.replay('notes_register', {'path': 'notes/2026-10-05-root-note.md', TARGET: self.project}, key)
        self.assertEqual(plain(again), plain(first))
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT COUNT(*) FROM documents WHERE kind=?',
                                                    (PROJECT_NOTE,)).fetchone()[0], 1)

    def test_the_operation_gets_the_notes_create_treatment(self):
        descriptor, create = self.registry.get('notes_register'), self.registry.get('notes_create')
        self.assertEqual(descriptor.scope_kinds, {'project'})
        self.assertEqual(descriptor.exposure, create.exposure)
        self.assertTrue(descriptor.description)
        self.assertIn('notes_register', {entry.name for entry in self.registry.entries()})
        self.assertIn('notes_register', owner_sessions.WRITE_OPERATIONS)


class RegisterRefusalTests(NoteRegisterFixture):
    """Every refusal the operation owes: path shape, the file itself, collisions and authority."""

    def test_paths_outside_notes_or_not_markdown_are_refused(self):
        self.file('readme.md')
        for path in ('readme.md', 'notes/report.txt', 'notes', 'notes/sub dir/../other.md', '/notes/abs.md',
                     'documents/note.md'):
            error = self.refusal('notes_register', {'path': path, TARGET: self.project})
            self.assertEqual(error['code'], 'validation_error', path)

    def test_a_nested_subproject_folder_is_refused(self):
        self.file('subprojects/child/notes/inner.md', b'# Inner\n')
        error = self.refusal('notes_register', {'path': 'subprojects/child/notes/inner.md', TARGET: self.project})
        self.assertEqual(error['code'], 'validation_error')
        self.assertIn('subproject', error['message'])

    def test_a_missing_or_non_regular_file_is_not_found(self):
        (self.notes / 'folder.md').mkdir()
        for path in ('notes/nope.md', 'notes/folder.md'):
            error = self.refusal('notes_register', {'path': path, TARGET: self.project})
            self.assertEqual(error['code'], 'not_found', path)

    def test_a_symlinked_note_is_refused_by_the_registered_file_rules(self):
        outside = self.file('outside.md', b'# Outside\n', folder=self.root)
        (self.notes / 'link.md').symlink_to(outside)
        error = self.refusal('notes_register', {'path': 'notes/link.md', TARGET: self.project})
        self.assertEqual(error['code'], 'forbidden')

    def test_a_non_utf8_file_is_refused(self):
        self.file('notes/binary.md', b'\xff\xfe\x00not text')
        error = self.refusal('notes_register', {'path': 'notes/binary.md', TARGET: self.project})
        self.assertEqual(error['code'], 'invalid_document')

    def test_a_file_over_the_text_size_limit_is_refused(self):
        self.file('notes/huge.md', b'# Huge\n' + b'x' * MAX_TEXT_BYTES)
        error = self.refusal('notes_register', {'path': 'notes/huge.md', TARGET: self.project})
        self.assertEqual(error['code'], 'validation_error')
        self.assertIn('size', error['message'])

    def test_an_already_registered_or_archived_path_is_a_conflict(self):
        identity = self.register()['document']['id']
        self.assertEqual(self.refusal('notes_register', {'path': 'notes/2026-10-05-root-note.md', TARGET: self.project})['code'],
                         'conflict')
        self.invoke('notes_delete', {'document_id': identity, TARGET: self.project}, expected_revision=1)
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE documents SET archived=1 WHERE id=?', (identity,))
        self.assertEqual(self.refusal('notes_register', {'path': 'notes/2026-10-05-root-note.md', TARGET: self.project})['code'],
                         'conflict')

    def test_another_projects_path_is_refused(self):
        self.file('notes/elsewhere.md')
        error = self.refusal('notes_register', {'path': 'notes/elsewhere.md', TARGET: self.other})
        self.assertEqual(error['code'], 'forbidden')

    def test_a_denied_principal_is_refused(self):
        self.file('notes/denied.md')
        self.policy.modes[(self.owner, self.project, 'notes_register')] = 'deny'
        error = self.refusal('notes_register', {'path': 'notes/denied.md', TARGET: self.project})
        self.assertEqual(error['code'], 'policy_denied')

    def test_the_file_changing_between_read_and_apply_is_refused_and_left_alone(self):
        note = self.file('notes/2026-10-05-raced.md', b'# Raced\n\nOriginal.\n')
        original = ApplyReceipts.create

        def change_the_file_during_preparation(receipts, plan, **options):
            row = original(receipts, plan, **options)
            note.write_bytes(b'# Raced\n\nChanged underneath.\n')
            return row

        with mock.patch.object(ApplyReceipts, 'create', change_the_file_during_preparation):
            error = self.refusal('notes_register', {'path': 'notes/2026-10-05-raced.md', TARGET: self.project})
        self.assertEqual(error['code'], 'revision_conflict')
        # The concurrent writer's bytes survive; nothing was registered.
        self.assertEqual(note.read_bytes(), b'# Raced\n\nChanged underneath.\n')
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT COUNT(*) FROM documents WHERE kind=?',
                                                    (PROJECT_NOTE,)).fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
