"""Recovery of interrupted dashboard edits against real layer and Git state."""
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401
from qorqut.agentic import browse_http, editor_recovery
from qorqut_agentic import AgenticLayer
from qorqut_agentic.errors import ValidationFailedError
from qorqut_operations.contracts import DomainError


class Interrupted(BaseException):
    pass


class EditorRecoveryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.layer = AgenticLayer.initialize(self.base / 'layer', self.base / 'state',
            git_user={'name': 'Test', 'email': 'test@example.invalid'})
        self.path = 'user-preferences/style.md'
        self.other = 'user-preferences/staged.md'
        target = self.layer.root / self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b'original\n')
        os.chmod(target, 0o600)
        git = self.layer.history.git
        git.run(['add', '--', self.path])
        git.run(['commit', '-q', '-m', 'Initial'])
        (self.layer.root / self.other).write_bytes(b'unrelated\n')
        git.run(['add', '--', self.other])
        self.staged = git.run(['ls-files', '--stage', '--', self.other]).stdout
        self.head = self.layer.history._head()
        self.sha = hashlib.sha256(b'original\n').hexdigest()

    def save(self):
        return browse_http.save_file(self.layer, 'owner', {'path': self.path, 'content': 'changed\n',
                                                            'expected_sha256': self.sha})

    def test_begin_rejects_changed_original_and_apply_failure_clears_journal(self):
        target = self.layer.root / self.path
        for before, mode in ((b'wrong', 0o600), (b'original\n', 0o644), (None, None)):
            with self.subTest(before=before, mode=mode), self.assertRaises(DomainError):
                editor_recovery.begin(self.layer, self.path, 'edit', before, b'changed\n', mode, self.head)
            self.assertFalse((self.base / 'state' / editor_recovery.JOURNAL).exists())
        self.layer.history.git.run(['add', '--', self.path])
        with patch.object(self.layer.authoring, 'apply', side_effect=RuntimeError('failed')):
            with patch.object(editor_recovery, '_index', return_value=False):
                with self.assertRaises(RuntimeError):
                    self.save()
        self.assertFalse((self.base / 'state' / editor_recovery.JOURNAL).exists())
        self.assertEqual(target.read_bytes(), b'original\n')

    def test_failed_commit_preserves_concurrent_index_or_mode(self):
        for change in ('index', 'mode'):
            with self.subTest(change=change):
                git = self.layer.history.git
                run = git.run
                target = self.layer.root / self.path
                def fail(args, **kwargs):
                    if args[0] == 'commit':
                        if change == 'index':
                            oid = run(['hash-object', '-w', '--stdin'], input=b'other staged\n').stdout.decode().strip()
                            run(['update-index', '--cacheinfo', '100644', oid, self.path])
                        else:
                            os.chmod(target, 0o400)
                        raise RuntimeError('commit failed')
                    return run(args, **kwargs)
                with patch.object(git, 'run', side_effect=fail), self.assertRaises(DomainError) as caught:
                    self.save()
                self.assertIn('changed meanwhile', caught.exception.message)
                self.assertEqual(target.read_bytes(), b'changed\n')
                self.assertTrue((self.base / 'state' / editor_recovery.JOURNAL).exists())
                if change == 'index':
                    self.assertEqual(run(['show', ':' + self.path]).stdout, b'other staged\n')
                else:
                    self.assertEqual(target.stat().st_mode & 0o777, 0o400)
                os.chmod(target, 0o600)
                target.write_bytes(b'original\n')
                run(['reset', '-q', 'HEAD', '--', self.path])
                editor_recovery.recover(self.layer)

    def test_a_deleted_original_that_git_never_held_is_restored(self):
        path = 'user-preferences/style-local.md'
        target = self.layer.root / path
        target.write_bytes(b'mine')
        os.chmod(target, 0o600)
        (self.layer.root / 'user-preferences/.gitignore').write_text('*-local.md\n')
        record = editor_recovery.begin(self.layer, path, 'delete', b'mine', None, 0o600, self.head)
        target.unlink()
        self.assertEqual(editor_recovery.classify(self.layer, record), 'rollback')
        self.assertIsNone(editor_recovery.recover(self.layer))
        self.assertEqual((target.read_bytes(), target.stat().st_mode & 0o777), (b'mine', 0o600))

    def test_interrupted_undo_finishes_index_reset(self):
        self.interrupt('stage')
        git = self.layer.history.git
        run = git.run
        def interrupt_reset(args, **kwargs):
            if args[0] == 'reset':
                raise Interrupted()
            return run(args, **kwargs)
        with patch.object(git, 'run', side_effect=interrupt_reset), self.assertRaises(Interrupted):
            editor_recovery.recover(self.layer)
        self.assertEqual((self.layer.root / self.path).read_bytes(), b'original\n')
        self.assertEqual(run(['show', ':' + self.path]).stdout, b'changed\n')
        self.assertIsNone(editor_recovery.recover(self.layer))
        self.assertFalse(run(['status', '--porcelain=v1', '--', self.path]).stdout)

    def test_clean_changed_head_clears_journal_and_logs(self):
        self.interrupt('stage')
        git = self.layer.history.git
        (self.layer.root / self.path).write_bytes(b'owner commit\n')
        git.run(['add', '--', self.path])
        git.run(['commit', '-q', '-m', 'Owner update', '--only', '--', self.path])
        with self.assertLogs('qorqut.agentic.editor_recovery', level='INFO') as logged:
            self.assertIsNone(editor_recovery.recover(self.layer))
        self.assertEqual(len(logged.output), 1)
        self.assertEqual((self.layer.root / self.path).read_bytes(), b'owner commit\n')

    def test_undo_restores_invalid_catalog_original_but_apply_still_validates(self):
        path = 'plugins/demo/agentic.yaml'
        target = self.layer.root / path
        target.parent.mkdir(parents=True)
        original = b'schema_version: [\n'
        target.write_bytes(original)
        os.chmod(target, 0o600)
        git = self.layer.history.git
        run = git.run
        run(['add', '--', path])
        run(['commit', '-q', '-m', 'Invalid catalog fixture', '--only', '--', path])
        def fail(args, **kwargs):
            if args[0] == 'commit':
                raise RuntimeError('commit failed')
            return run(args, **kwargs)
        with patch.object(git, 'run', side_effect=fail), self.assertRaises(DomainError) as caught:
            browse_http.delete_file(self.layer, 'owner', {'path': path,
                'expected_sha256': hashlib.sha256(original).hexdigest()})
        self.assertIn('nothing was changed', caught.exception.message)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertFalse(run(['status', '--porcelain=v1', '--', path]).stdout)
        attr = {'actor_id': 'owner', 'actor_kind': 'human', 'reason': 'test', 'source_refs': []}
        with self.assertRaises(ValidationFailedError):
            self.layer.authoring.apply(attr, [{'op': 'create', 'path': 'plugins/other/agentic.yaml',
                'content_base64': base64.b64encode(original).decode('ascii')}])

    def interrupt(self, point):
        if point == 'apply':
            target, name = self.layer.history, 'commit'
            replacement = lambda *args, **kwargs: (_ for _ in ()).throw(Interrupted())
        elif point == 'stage':
            target, name = self.layer.history.git, 'run'
            run = target.run
            def replacement(args, **kwargs):
                if args[0] == 'commit':
                    raise Interrupted()
                return run(args, **kwargs)
        else:
            target, name = self.layer.changes, 'link_commit'
            replacement = lambda *args, **kwargs: (_ for _ in ()).throw(Interrupted())
        with patch.object(target, name, side_effect=replacement), self.assertRaises(Interrupted):
            self.save()
        self.layer = AgenticLayer.open(self.base / 'layer', self.base / 'state')

    def test_interrupted_apply_stage_and_link_recover_once(self):
        for point in ('apply', 'stage', 'link'):
            with self.subTest(point=point):
                self.interrupt(point)
                journal = self.base / 'state' / editor_recovery.JOURNAL
                record = json.loads(journal.read_text())
                self.assertEqual(journal.stat().st_mode & 0o777, 0o600)
                self.assertEqual((journal.parent / record['folder']).stat().st_mode & 0o777, 0o700)
                self.assertIsNone(editor_recovery.recover(self.layer))
                self.assertIsNone(editor_recovery.recover(self.layer))
                self.assertFalse(journal.exists())
                self.assertFalse((journal.parent / record['folder']).exists())
                self.assertEqual(self.layer.history.git.run(['ls-files', '--stage', '--', self.other]).stdout,
                                 self.staged)
                if point == 'link':
                    self.assertNotEqual(self.layer.history._head(), self.head)
                    self.assertEqual((self.layer.root / self.path).read_bytes(), b'changed\n')
                    change = self.layer.changes.get(record['change_id'])['change']
                    self.assertEqual(change['files'][0]['commit'], self.layer.history._head())
                else:
                    self.assertEqual(self.layer.history._head(), self.head)
                    self.assertEqual((self.layer.root / self.path).read_bytes(), b'original\n')
                    self.assertEqual((self.layer.root / self.path).stat().st_mode & 0o777, 0o600)
                    self.assertFalse(self.layer.history.git.run(['status', '--porcelain=v1', '--', self.path]).stdout)

    def test_staged_create_and_binary_delete_restore_original_state(self):
        git = self.layer.history.git
        binary = 'user-preferences/binary.bin'
        target = self.layer.root / binary
        target.write_bytes(b'\xff\x00')
        os.chmod(target, 0o600)
        git.run(['add', '--', binary])
        git.run(['commit', '-q', '-m', 'Add binary', '--only', '--', binary])
        new = 'user-preferences/new.md'
        run = git.run
        def stop_commit(args, **kwargs):
            if args[0] == 'commit':
                raise Interrupted()
            return run(args, **kwargs)
        for action in ('create', 'delete'):
            with self.subTest(action=action), patch.object(git, 'run', side_effect=stop_commit):
                with self.assertRaises(Interrupted):
                    if action == 'create':
                        browse_http.create_file(self.layer, 'owner', {'path': new, 'content': 'created'})
                    else:
                        browse_http.delete_file(self.layer, 'owner', {'path': binary,
                            'expected_sha256': hashlib.sha256(b'\xff\x00').hexdigest()})
            reopened = AgenticLayer.open(self.base / 'layer', self.base / 'state')
            self.assertIsNone(editor_recovery.recover(reopened))
            self.assertFalse((self.layer.root / new).exists())
            self.assertEqual(target.read_bytes(), b'\xff\x00')
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertFalse(run(['status', '--porcelain=v1', '--', new, binary]).stdout)
            self.assertEqual(run(['ls-files', '--stage', '--', self.other]).stdout, self.staged)

    def test_repeated_link_failure_does_not_block_next_write(self):
        next_path = 'user-preferences/next.md'
        original_link = self.layer.changes.link_commit
        attempts = []
        def link(commit, committed):
            attempts.append(commit)
            if len(attempts) <= 2:
                raise RuntimeError('link failed')
            return original_link(commit, committed)
        with patch.object(self.layer.changes, 'link_commit', side_effect=link):
            with self.assertLogs('qorqut.agentic.browse_http', level='ERROR'):
                self.save()
            commit = self.layer.history._head()
            with self.assertLogs('qorqut.agentic.editor_recovery', level='ERROR') as logged:
                browse_http.create_file(self.layer, 'owner', {'path': next_path, 'content': 'next'})
        self.assertEqual(len(logged.output), 1)
        self.assertIn(self.path, logged.output[0])
        self.assertIn(commit, logged.output[0])
        self.assertEqual(len(attempts), 3)
        self.assertEqual((self.layer.root / next_path).read_text(), 'next')
        self.assertFalse((self.base / 'state' / editor_recovery.JOURNAL).exists())

    def test_divergent_edit_blocks_writes_until_manually_restored(self):
        self.interrupt('stage')
        target = self.layer.root / self.path
        target.write_bytes(b'owner edit\n')
        self.assertEqual(editor_recovery.recover(self.layer), self.path)
        with self.assertRaises(DomainError) as caught:
            browse_http.create_file(self.layer, 'owner', {'path': 'user-preferences/new.md', 'content': 'new'})
        self.assertEqual(caught.exception.code, 'recovery_conflict')
        self.assertEqual(caught.exception.details['path'], self.path)
        self.assertEqual(target.read_bytes(), b'owner edit\n')
        self.assertEqual(self.layer.history.git.run(['ls-files', '--stage', '--', self.other]).stdout, self.staged)
        self.layer.history.git.run(['checkout', '-q', 'HEAD', '--', self.path])
        os.chmod(target, 0o644)  # A checkout does not bring the earlier 0600 back.
        self.assertIsNone(editor_recovery.recover(self.layer))
        self.assertFalse((self.base / 'state' / editor_recovery.JOURNAL).exists())
        self.assertEqual(self.save()['sha256'], hashlib.sha256(b'changed\n').hexdigest())
