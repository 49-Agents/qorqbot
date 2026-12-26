"""notes_create folders and the notes_update edits/append modes, with the unchanged revision and outside-edit rules.

A folder places the note at ``notes/<folder>/<date>-<slug>.md`` (missing folders are created by the write path, the
path is still allocated by ``free_path``), ``edits`` replaces exact old text and ``append`` adds text after one
newline — each mode keeps ``expected_revision`` (``plans.require_revision`` through the store's write) and the
outside-edit refusal, and only one of ``body``, ``edits`` or ``append`` may ride a call."""
from datetime import timedelta
import unittest
from unittest import mock
from pathlib import Path
import tempfile

from qorqut.composition.assembly import host_assembly
from qorqut.composition.files import FileTargetResolver
from qorqut.service.changes import ChangeFeed
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import InvocationContext, PolicyDecision, Principal, new_id, plain
from qorqut_operations.document_history import files as history_files
from qorqut_operations.document_history.text import EXTERNAL_AUTHOR
from qorqut_operations.documents.library import SourceLibrary
from qorqut_operations.documents.operations import DocumentSources
from qorqut_operations.documents.store import DocumentStore
from qorqut_operations.roles import SESSION_ROLE
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.executor import PreparedFileExecutor
from qorqut_operations.storage.files import FileApplier
from qorqut_operations.storage.locks import LockPaths

STAMP = '2026-12-11T12:00:00Z'


class Policy:
    """Allow every operation; these tests exercise the document service's own rules."""

    def resolve(self, context, descriptor, targets, uow):
        return PolicyDecision('allow', 'test')


class NoteErgonomicsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.db = Database(self.root / 'operations.sqlite3', assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.agent, self.project = new_id(), new_id(), new_id()
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=self.owner, kind='human', display_name='Owner',
                active=1, created_at=STAMP, updated_at=STAMP))
            uow.repository('installation').insert(dict(id='service', installation_id=new_id(),
                owner_principal_id=self.owner, created_at=STAMP, updated_at=STAMP))
            uow.repository('principals').insert(dict(id=self.agent, kind='agent', display_name='Worker',
                active=1, created_at=STAMP, updated_at=STAMP))
            uow.repository('agent_profiles', project_id=None).insert(dict(agent_id=self.agent, principal_id=self.agent,
                name='worker', workspace=str(self.root / 'agent'),
                status='active', profile_json={'status': 'active', 'role': {'id': SESSION_ROLE}, 'scope': {
                    'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}},
                created_at=STAMP, updated_at=STAMP))
            uow.repository('projects').insert({'id': self.project, 'slug': 'launch', 'name': 'Launch',
                'workspace': str(self.root / 'launch')})
        self.project_root = self.root / 'launch'
        self.project_root.mkdir()  # The project's folder exists; its notes tree does not yet.
        self.store = DocumentStore(self.db, operations_root=self.root,
            document_root=lambda project, path: self.root if project is None else self.project_root)
        self.registry = OperationRegistry(())
        self.app = Application(self.db, self.registry, policy=Policy())
        self.documents = DocumentSources(self.store, SourceLibrary(self.store))
        self.documents.register(self.registry, self.app)
        self.app.file_executor = PreparedFileExecutor(self.db, FileApplier(self.db,
            FileTargetResolver(lambda resource: self.store.resolve_file_target(resource)).seal(),
            locks=LockPaths.under(self.root / 'locks')))
        self.ctx = InvocationContext(Principal(self.agent, 'agent'), source='mcp', project_id=self.project,
            allowed_project_ids=frozenset({self.project}), profile_revision=1)
        self.owner_ctx = InvocationContext(Principal(self.owner, 'human'), source='dashboard',
            allowed_project_ids=frozenset({self.project}), global_capabilities={'read_global_context'})

    # -- calls ----------------------------------------------------------------------------------------------------------

    def call(self, operation, arguments, ctx=None, revision=None):
        options = {'idempotency_key': new_id()}
        if revision is not None:
            options['expected_revision'] = revision
        result = self.app.invoke(ctx or self.ctx, operation, arguments, options)
        return result.status, plain(result.data if result.status == 'ok' else result.error)

    def create(self, body='First line.', **extra):
        status, data = self.call('notes_create', {'title': 'Strategy', 'body': body,
            'target_project_id': self.project, **extra})
        self.assertEqual(status, 'ok', data)
        return data['document']

    def update(self, document, content, *, ctx=None, revision=None):
        return self.call('notes_update', {'document_id': document['id'], 'target_project_id': self.project,
            **content}, ctx=ctx, revision=revision)

    def read_note(self, document_id, ctx=None):
        status, data = self.call('notes_get', {'document_id': document_id}, ctx=ctx)
        self.assertEqual(status, 'ok', data)
        return data['document']

    def note_file(self, document):
        return self.project_root / document['path']

    # -- folders -------------------------------------------------------------------------------------------------------

    def test_a_folder_places_the_note_and_creates_its_missing_directories(self):
        document = self.create(folder='strategy-notes', body='Foldered body.')
        path = Path(document['path'])
        self.assertEqual(path.parts[:2], ('notes', 'strategy-notes'))
        self.assertEqual(path.suffix, '.md')
        self.assertTrue(path.name.endswith('-strategy.md'), document['path'])
        self.assertTrue(self.note_file(document).is_file())
        self.assertIn(b'Foldered body.', self.note_file(document).read_bytes())
        with self.db.read() as uow:
            row = uow.repository('documents', project_id=self.project).get(document['id'])
            self.assertEqual(row['path'], document['path'])
            self.assertEqual(row['kind'], 'project_owned_note')

    def test_a_nested_folder_and_a_second_note_in_the_same_folder_do_not_collide(self):
        first = self.create(folder='legal/ip-assignment', title='Assignment')
        second = self.create(folder='legal/ip-assignment', title='Assignment')
        self.assertTrue(first['path'].startswith('notes/legal/ip-assignment/'), first['path'])
        self.assertNotEqual(first['path'], second['path'])
        self.assertEqual(Path(second['path']).parent, Path(first['path']).parent)
        self.assertTrue(second['path'].endswith('-assignment-2.md'), second['path'])
        self.assertTrue(self.note_file(first).is_file() and self.note_file(second).is_file())

    def test_a_note_without_a_folder_stays_directly_under_notes(self):
        document = self.create()
        self.assertEqual(Path(document['path']).parts[0], 'notes')
        self.assertEqual(len(Path(document['path']).parts), 2, document['path'])

    def test_four_folder_levels_are_accepted(self):
        document = self.create(folder='legal/forms/old/assignment')
        self.assertEqual(Path(document['path']).parts[:5], ('notes', 'legal', 'forms', 'old', 'assignment'))

    def test_a_deep_folder_is_refused(self):
        status, error = self.call('notes_create', {'title': 'Deep', 'body': 'x', 'target_project_id': self.project,
            'folder': 'a/b/c/d/e'})
        self.assertEqual((status, error['code']), ('error', 'validation_error'), error)
        self.assertIn('folder', error['message'])

    def test_invalid_folders_are_refused(self):
        for folder in ('..', '../escape', 'a/../b', '/absolute', 'a b', 'Notes', 'a//b', 'a/', '.', 'a/.'):
            with self.subTest(folder=folder):
                status, error = self.call('notes_create', {'title': 'Bad', 'body': 'x',
                    'target_project_id': self.project, 'folder': folder})
                self.assertEqual((status, error['code']), ('error', 'validation_error'), error)
                self.assertIn('folder', error['message'])
        self.assertFalse((self.project_root / 'notes').exists())

    def test_the_owner_journal_note_takes_a_folder_too(self):
        status, data = self.call('notes_create', {'title': 'Journal', 'body': 'Day one.', 'folder': 'deep/thoughts'},
                                 ctx=self.owner_ctx)
        self.assertEqual(status, 'ok', data)
        document = data['document']
        self.assertEqual(Path(document['path']).parts[:3], ('notes', 'deep', 'thoughts'))
        self.assertTrue((self.root / document['path']).is_file())
        self.assertNotIn('folder', document['metadata'])

    # -- edits ---------------------------------------------------------------------------------------------------------

    def test_edits_replace_their_old_text_exactly_once_in_order(self):
        document = self.create(body='alpha beta gamma')
        status, data = self.update(document, {'edits': [{'old': 'beta', 'new': 'BETA'},
                                                        {'old': 'BETA', 'new': 'delta'}]}, revision=document['revision'])
        self.assertEqual(status, 'ok', data)
        note = self.read_note(document['id'])
        self.assertEqual(note['body'], 'alpha delta gamma')
        self.assertEqual(note['revision'], document['revision'] + 1)

    def test_an_edit_that_does_not_occur_exactly_once_names_itself_and_writes_nothing(self):
        for body, edits, failing in (('one two one', [{'old': 'one', 'new': '1'}], 'edits[0]'),
                                     ('one two', [{'old': 'missing', 'new': '1'}], 'edits[0]'),
                                     ('one two one', [{'old': 'two', 'new': '2'}, {'old': 'one', 'new': '1'}], 'edits[1]')):
            with self.subTest(failing=failing):
                document = self.create(body=body)
                status, error = self.update(document, {'edits': edits}, revision=document['revision'])
                self.assertEqual((status, error['code']), ('error', 'validation_error'), error)
                self.assertIn(failing, error['message'])
                self.assertIn('exactly one', error['message'])
                note = self.read_note(document['id'])
                self.assertEqual(note['body'], body)
                self.assertEqual(note['revision'], document['revision'])

    def test_edits_can_combine_with_metadata_but_not_with_body_or_append(self):
        document = self.create(body='keep this')
        status, data = self.update(document, {'edits': [{'old': 'this', 'new': 'that'}],
            'metadata': {'pinned': True}}, revision=document['revision'])
        self.assertEqual(status, 'ok', data)
        note = self.read_note(document['id'])
        self.assertEqual((note['body'], note['metadata']['pinned']), ('keep that', True))

    def test_two_content_modes_in_one_call_are_refused(self):
        document = self.create(body='base')
        content = ({'body': 'x', 'edits': [{'old': 'base', 'new': 'y'}]},
                   {'body': 'x', 'append': 'y'},
                   {'edits': [{'old': 'base', 'new': 'y'}], 'append': 'y'},
                   {'body': 'x', 'edits': [{'old': 'base', 'new': 'y'}], 'append': 'y'})
        for combined in content:
            with self.subTest(sorted(combined)):
                status, error = self.update(document, combined, revision=document['revision'])
                self.assertEqual((status, error['code']), ('error', 'validation_error'), error)
                self.assertEqual(error['message'], 'notes_update takes one of body, edits or append')
        self.assertEqual(self.read_note(document['id'])['body'], 'base')

    def test_the_full_body_mode_still_replaces_the_whole_body(self):
        document = self.create(body='old paragraph')
        status, data = self.update(document, {'body': 'new paragraph'}, revision=document['revision'])
        self.assertEqual(status, 'ok', data)
        note = self.read_note(document['id'])
        self.assertEqual((note['body'], note['revision']), ('new paragraph', document['revision'] + 1))

    def test_a_metadata_only_update_without_any_content_mode_still_works(self):
        document = self.create(body='unchanged')
        status, data = self.update(document, {'metadata': {'pinned': True, 'tags': ['later']}}, revision=document['revision'])
        self.assertEqual(status, 'ok', data)
        note = self.read_note(document['id'])
        self.assertEqual((note['body'], note['metadata']['pinned'], note['metadata']['tags']),
                         ('unchanged', True, ['later']))

    # -- append --------------------------------------------------------------------------------------------------------

    def test_append_adds_text_after_one_newline_separator(self):
        for body, appended, expected in (('First', 'Second', 'First\nSecond'),
                                         ('First\n', 'Second', 'First\nSecond'),
                                         ('', 'First', 'First'),
                                         ('First\n\n', 'Second', 'First\n\nSecond')):
            with self.subTest(body=body):
                document = self.create(body=body)
                status, data = self.update(document, {'append': appended}, revision=document['revision'])
                self.assertEqual(status, 'ok', data)
                self.assertEqual(self.read_note(document['id'])['body'], expected)

    def test_two_appends_stack_in_order(self):
        document = self.create(body='Day one.')
        status, data = self.update(document, {'append': 'Day two.'}, revision=document['revision'])
        self.assertEqual(status, 'ok', data)
        note = self.read_note(document['id'])
        self.update(note, {'append': 'Day three.'}, revision=note['revision'])
        self.assertEqual(self.read_note(document['id'])['body'], 'Day one.\nDay two.\nDay three.')

    # -- revision and outside-edit guarantees --------------------------------------------------------------------------

    def test_edits_hold_the_expected_revision(self):
        document = self.create(body='v1')
        missing = self.update(document, {'edits': [{'old': 'v1', 'new': 'v2'}]})
        self.assertEqual((missing[0], missing[1]['code']), ('error', 'revision_conflict'), missing[1])
        self.assertIn('expected_revision is required', missing[1]['message'])
        stale = self.update(document, {'edits': [{'old': 'v1', 'new': 'v2'}]}, revision=document['revision'] + 5)
        self.assertEqual((stale[0], stale[1]['code']), ('error', 'revision_conflict'), stale[1])
        status, data = self.update(document, {'edits': [{'old': 'v1', 'new': 'v2'}]}, revision=document['revision'])
        self.assertEqual(status, 'ok', data)
        again = self.update(document, {'edits': [{'old': 'v2', 'new': 'v3'}]}, revision=document['revision'])
        self.assertEqual((again[0], again[1]['code']), ('error', 'revision_conflict'), again[1])
        self.assertEqual(again[1]['current_revision'], document['revision'] + 1)

    def test_append_holds_the_expected_revision(self):
        document = self.create(body='v1')
        missing = self.update(document, {'append': 'v2'})
        self.assertEqual((missing[0], missing[1]['code']), ('error', 'revision_conflict'), missing[1])
        self.assertIn('expected_revision is required', missing[1]['message'])
        stale = self.update(document, {'append': 'v2'}, revision=document['revision'] + 5)
        self.assertEqual((stale[0], stale[1]['code']), ('error', 'revision_conflict'), stale[1])
        status, data = self.update(document, {'append': 'v2'}, revision=document['revision'])
        self.assertEqual(status, 'ok', data)
        self.assertEqual(self.read_note(document['id'])['body'], 'v1\nv2')
        again = self.update(document, {'append': 'v3'}, revision=document['revision'])
        self.assertEqual((again[0], again[1]['code']), ('error', 'revision_conflict'), again[1])

    def test_an_outside_edit_still_refuses_edits_and_append(self):
        document = self.create(body='registered bytes')
        self.note_file(document).write_bytes(self.note_file(document).read_bytes() + b'outside bytes\n')
        for content in ({'append': 'more'}, {'edits': [{'old': 'registered', 'new': 'other'}]}):
            with self.subTest(sorted(content)):
                status, error = self.update(document, content, revision=document['revision'])
                self.assertEqual((status, error['code']), ('error', 'revision_conflict'), error)
        self.assertIn(b'outside bytes', self.note_file(document).read_bytes())

    # -- global journal updates ----------------------------------------------------------------------------------------

    def test_the_owner_can_edit_and_append_journal_notes(self):
        status, data = self.call('notes_create', {'title': 'Journal', 'body': 'Day one.'}, ctx=self.owner_ctx)
        document = data['document']
        status, data = self.call('notes_update', {'document_id': document['id'],
            'edits': [{'old': 'Day one.', 'new': 'Day one, revised.'}]}, ctx=self.owner_ctx, revision=document['revision'])
        self.assertEqual(status, 'ok', data)
        note = self.read_note(document['id'], ctx=self.owner_ctx)
        self.assertEqual(note['body'], 'Day one, revised.')
        status, data = self.call('notes_update', {'document_id': document['id'], 'append': 'Day two.'},
                                 ctx=self.owner_ctx, revision=note['revision'])
        self.assertEqual(status, 'ok', data)
        self.assertEqual(self.read_note(document['id'], ctx=self.owner_ctx)['body'], 'Day one, revised.\nDay two.')

    # -- one stretch of writing in the history ---------------------------------------------------------------------------

    def journal_page(self, body='Start.'):
        status, data = self.call('notes_create', {'title': 'Journal', 'body': body}, ctx=self.owner_ctx)
        self.assertEqual(status, 'ok', data)
        return data['document']['id']

    def write(self, identity, body, ctx=None):
        """As the dashboard saves an open page: on the revision and the hash it last saw."""
        ctx = ctx or self.owner_ctx
        shown = self.read_note(identity, ctx=ctx)
        status, data = self.call('notes_update', {'document_id': identity, 'body': body,
            'expected_content_hash': shown['content_hash']}, ctx=ctx, revision=shown['revision'])
        self.assertEqual(status, 'ok', data)
        self.assertEqual(self.read_note(identity, ctx=ctx)['body'].strip(), body.strip())   # the file takes every save

    def versions(self, identity):
        """Each version's own text (below its front matter) and author, oldest first."""
        with self.db.read() as uow:
            return [(row[0].split('---\n')[-1].strip(), row[1]) for row in uow.connection.execute(
                'SELECT content,author_id FROM qdv_document_versions WHERE document_id=? ORDER BY version', (identity,))]

    def test_the_saves_of_one_stretch_add_no_version_and_its_last_text_is_kept(self):
        identity = self.journal_page()
        for body in ('Start. One', 'Start. One two', 'Start. One two three'):
            self.write(identity, body)
        self.assertEqual(self.versions(identity), [('Start.', self.owner)])
        with mock.patch.object(history_files, 'WRITING_STRETCH', timedelta(0)):      # later: the next stretch begins
            self.write(identity, 'Another day')
        self.assertEqual(self.versions(identity), [('Start.', self.owner), ('Start. One two three', self.owner),
                                                   ('Another day', self.owner)])

    def test_a_save_that_takes_a_passage_away_keeps_the_text_before_it(self):
        identity, passage = self.journal_page(), 'A long thought. ' * 40
        self.write(identity, passage)
        self.write(identity, 'Gone')
        self.assertEqual([text for text, _ in self.versions(identity)], ['Start.', passage.strip(), 'Gone'])

    def test_text_changed_outside_is_recorded_as_such_within_a_stretch(self):
        identity = self.journal_page()
        self.write(identity, 'Start. Mine')
        path = self.root / self.read_note(identity, ctx=self.owner_ctx)['path']
        path.write_bytes(path.read_bytes().replace(b'Mine', b'Theirs'))
        self.write(identity, 'Start. Theirs and mine')
        self.assertEqual(self.versions(identity)[1:], [('Start. Theirs', EXTERNAL_AUTHOR), ('Start. Theirs and mine', self.owner)])

    def test_an_agents_edits_are_each_a_version(self):
        document = self.create(body='v1')
        for text in ('v2', 'v3'):
            status, data = self.update(document, {'append': text}, revision=self.read_note(document['id'])['revision'])
            self.assertEqual(status, 'ok', data)
        self.assertEqual(len(self.versions(document['id'])), 3)

    # -- an archived note comes back -------------------------------------------------------------------------------------

    def test_an_archived_page_comes_back_once_and_only_for_its_owner(self):
        identity = self.journal_page()
        def archive(ctx, **extra):
            return self.call('notes_delete', {'document_id': identity, **extra}, ctx=ctx,
                             revision=self.read_note(identity, ctx=self.owner_ctx)['revision'])
        listed = lambda: [row['id'] for row in self.call('notes_list', {}, ctx=self.owner_ctx)[1]['items']]
        self.assertEqual(archive(self.owner_ctx, restore=True)[1]['code'], 'invalid_transition')
        self.assertEqual(archive(self.owner_ctx)[0], 'ok')
        self.assertNotIn(identity, listed())
        self.assertEqual(archive(self.ctx, restore=True)[1]['code'], 'not_found')
        self.assertNotIn(identity, listed())
        self.assertEqual(archive(self.owner_ctx, restore=True)[0], 'ok')
        self.assertIn(identity, listed())
        self.assertEqual(self.read_note(identity, ctx=self.owner_ctx)['body'].strip(), 'Start.')


if __name__ == '__main__':
    unittest.main()
