"""Moved-file redirects and the notes-to-work maintenance tool."""
import asyncio
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from starlette.requests import Request

from qorqut.domains.file_links import FileLinks
from qorqut.file_viewer import files
from qorqut.file_viewer.service import FileViewer
from qorqut.transport.http import HTTPAPI
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage import moved_files
from qorqut_operations.storage.admission import InstallationRecoveryLock, RecoveryAdmission

SCRIPT = Path(__file__).resolve().parents[2] / 'tools/notes_backlog/move_to_work.py'
spec = importlib.util.spec_from_file_location('move_to_work', SCRIPT)
move = importlib.util.module_from_spec(spec)
spec.loader.exec_module(move)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.instance = Path(self.temp.name).resolve() / 'instance'
        self.root = self.instance / 'operations'
        (self.root / '.runtime').mkdir(parents=True)
        self.notes = self.root / 'projects/alpha/notes'
        self.notes.mkdir(parents=True)
        self.dbpath = self.root / '.runtime/operations.sqlite3'
        with closing(sqlite3.connect(self.dbpath)) as db, db:
            db.executescript('''
                CREATE TABLE projects(id TEXT, slug TEXT, folder TEXT, archived_at TEXT);
                INSERT INTO projects VALUES ('p', 'alpha', NULL, NULL);
                CREATE TABLE documents(id TEXT, project_id TEXT, path TEXT, metadata_json TEXT);
                CREATE TABLE tasks(title TEXT, fields_json TEXT);
                CREATE TABLE thread_messages(item_type TEXT, body TEXT);
                CREATE TABLE timeline_entries(text TEXT);
                CREATE TABLE signoffs(preview_json TEXT);
                CREATE TABLE signoff_notes(body TEXT);
                CREATE TABLE agent_messages(body TEXT);
            ''')

    def create(self, relative, data=b'hello'):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def plan(self, *, md=(), all_non_md=True):
        listed = None
        if md:
            listed = Path(self.temp.name) / 'md-list.txt'
            listed.write_text(''.join(str(self.root / path) + '\n' for path in md), encoding='utf-8')
        return move.make_plan(self.instance, listed, all_non_md)

    def register(self, path, identity='doc'):
        with closing(sqlite3.connect(self.dbpath)) as db, db:
            db.execute('INSERT INTO documents VALUES (?, ?, ?, ?)', (identity, 'p', path, '{}'))

    def map_entry(self, source, dest):
        return {'from': source, 'to': dest, 'moved_at': '2026-12-11T00:00:00Z', 'by': 'owner'}


class RedirectTests(Fixture):
    def test_link_keeps_lexical_contract_and_viewer_reads_moved_file(self):
        old, new = 'projects/alpha/notes/report.md', 'projects/alpha/work/report.md'
        self.create(new, b'The moved report')
        moved_files.append(self.root, [self.map_entry(old, new)])
        operation = FileLinks(None, SimpleNamespace(operations=self.root))
        with patch('qorqut.domains.file_links.normalize_path', wraps=__import__(
                'qorqut.file_viewer.paths', fromlist=['normalize_path']).normalize_path):
            answer = operation.read(None, {'path': old}, None, None)
        self.assertEqual(answer['target']['path'], old)
        self.assertEqual(answer['checked'], 'not_checked')
        viewer = FileViewer(SimpleNamespace(root=self.root), lambda _: None)
        selector = viewer.selector(parse_qsl(urlsplit(answer['viewer_url']).query))
        with patch.object(viewer, 'managed_for_path', return_value=None):
            self.assertEqual(viewer.metadata(selector)['path'], old)
            self.assertIn('The moved report', viewer.content(selector)['text'])
        name, _, opened = viewer.download(selector)
        self.assertEqual(name, 'report.md')
        try:
            self.assertEqual(opened.read_preview(100)[0], b'The moved report')
        finally:
            opened.close()
        self.assertEqual((self.root / '.runtime/moved-files.json').stat().st_mode & 0o777, 0o600)

    def test_existing_source_wins_and_symlinks_are_never_followed(self):
        old, new = 'projects/alpha/notes/report.md', 'projects/alpha/work/report.md'
        self.create(old, b'original')
        self.create(new, b'moved')
        moved_files.append(self.root, [self.map_entry(old, new)])
        opened = files.open_regular(self.root, old)
        try:
            self.assertEqual(opened.read_preview(100)[0], b'original')
        finally:
            opened.close()
        (self.root / old).unlink()
        (self.root / new).unlink()
        (self.root / new).symlink_to('/etc/passwd')
        with self.assertRaises(DomainError) as caught:
            files.open_regular(self.root, old)
        self.assertEqual(caught.exception.code, 'symlink_not_followed')

    def test_map_refuses_escape_chains_and_different_destinations(self):
        old, new = 'projects/alpha/notes/x', 'projects/alpha/work/x'
        moved_files.append(self.root, [self.map_entry(old, new)])
        for entry in [self.map_entry('projects/alpha/notes/y', '../outside'),
                      self.map_entry(new, 'projects/alpha/work/z'),
                      self.map_entry(old, 'projects/alpha/work/different')]:
            with self.subTest(entry=entry), self.assertRaises(DomainError):
                moved_files.append(self.root, [entry])
        self.assertEqual(moved_files.destination(self.root, old), new)

    def test_html_relative_images_follow_individual_redirects(self):
        old = 'projects/alpha/notes/page.html'
        new = 'projects/alpha/work/page.html'
        image_old = 'projects/alpha/notes/image.png'
        image_new = 'projects/alpha/work/image.png'
        self.create(new, b'<img src="image.png">')
        self.create(image_new, bytes.fromhex('89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000a49444154789c6300010000050001'))
        moved_files.append(self.root, [self.map_entry(old, new), self.map_entry(image_old, image_new)])
        viewer = FileViewer(SimpleNamespace(root=self.root), lambda _: None)
        _, _, body = viewer.page(viewer.selector([('path', old)]))
        self.assertIn(b'data:image/png;base64,', body)

    def test_moved_html_resolves_a_new_sibling_from_its_current_directory(self):
        old, new = 'projects/alpha/notes/page.html', 'projects/alpha/work/page.html'
        self.create(new, b'<img src="new.png">')
        self.create('projects/alpha/work/new.png', bytes.fromhex('89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000a49444154789c6300010000050001'))
        moved_files.append(self.root, [self.map_entry(old, new)])
        viewer = FileViewer(SimpleNamespace(root=self.root), lambda _: None)
        _, _, body = viewer.page(viewer.selector([('path', old)]))
        self.assertIn(b'data:image/png;base64,', body)

    def test_owner_api_reads_the_moved_file_by_old_path(self):
        old = 'projects/alpha/notes/report.md'
        new = 'projects/alpha/work/report.md'
        self.create(new, b'from work')
        moved_files.append(self.root, [self.map_entry(old, new)])
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = SimpleNamespace(root=self.root)
        request = Request({'type': 'http', 'method': 'GET', 'path': '/api/root/files/content',
                           'query_string': ('path=' + old).encode(), 'headers': [],
                           'qorqut.request_id': 'test'})
        response = asyncio.run(api.files_route(request, None, ['content']))
        self.assertIn('from work', json.loads(response.body)['data']['text'])

    def test_redirects_never_enable_writes_to_a_missing_content_path(self):
        old = 'projects/alpha/content/piece/report.md'
        new = 'projects/alpha/work/report.md'
        self.create(new, b'from work')
        moved_files.append(self.root, [self.map_entry(old, new)])
        viewer = FileViewer(SimpleNamespace(root=self.root), lambda _: None)
        with self.assertRaises(DomainError) as caught:
            viewer.save(viewer.selector([('path', old)]), 'changed', '0' * 64)
        self.assertEqual(caught.exception.code, 'not_found')
        self.assertFalse((self.root / old).exists())
        self.assertEqual((self.root / new).read_bytes(), b'from work')


class MoveTests(Fixture):
    def test_cli_plans_without_instance_writes_and_applies_the_saved_plan(self):
        old = 'projects/alpha/notes/a.md'
        self.create(old)
        self.create('projects/alpha/notes/b.png', b'png')
        listing = Path(self.temp.name) / 'list.txt'
        listing.write_text(str(self.root / old) + '\n')
        plan = Path(self.temp.name) / 'plan.json'
        cmd = [sys.executable, '-B', str(SCRIPT), '--instance-root', str(self.instance)]
        preview = subprocess.run([*cmd, '--md-list', str(listing), '--all-non-md', '--plan', str(plan)],
                                 capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(preview.stdout)['moves'], 2)
        self.assertFalse((self.root / '.runtime/moved-files.json').exists())
        self.assertTrue((self.root / old).exists())
        applied = subprocess.run([*cmd, '--apply', str(plan)], capture_output=True, text=True, check=True)
        self.assertEqual(len(json.loads(applied.stdout)['moved']), 2)
        self.assertEqual(moved_files.destination(self.root, old), 'projects/alpha/work/a.md')

    def test_move_reference_counts_redirect_cleanup_and_idempotency(self):
        old = 'projects/alpha/notes/folder/a.md'
        new = 'projects/alpha/work/folder/a.md'
        self.create(old)
        self.create('projects/alpha/notes/folder/image.png', b'png')
        doc = self.create('projects/alpha/notes/registered.md', (old + '\n').encode())
        self.register('notes/registered.md')
        with closing(sqlite3.connect(self.dbpath)) as db, db:
            db.execute('INSERT INTO tasks VALUES (?, ?)', ('ref', ' '.join((old, str(self.root / old), move.LEGACY_ROOT + '/' + old))))
            db.execute('INSERT INTO thread_messages VALUES (?, ?)', ('task', old))
            db.execute('INSERT INTO thread_messages VALUES (?, ?)', ('other', old))
            db.execute('INSERT INTO agent_messages VALUES (?)', (old,))
        plan = self.plan(md=[old])
        self.assertEqual(len(plan['moves']), 2)
        self.assertEqual(plan['conflicts'], [])
        self.assertEqual(plan['references']['per_path'][old]['tasks'], 3)
        self.assertEqual(plan['references']['per_path'][old]['thread_messages'], 1)
        self.assertEqual(plan['references']['per_path'][old]['agent_messages'], 1)
        self.assertEqual(plan['references']['per_path'][old]['documents_files'], 1)
        result = move.apply_plan(self.instance, plan)
        self.assertEqual(len(result['moved']), 2)
        self.assertEqual(result['conflicts'], [])
        self.assertEqual((self.root / new).read_bytes(), b'hello')
        self.assertFalse((self.notes / 'folder').exists())
        self.assertTrue(doc.exists())
        self.assertEqual(moved_files.destination(self.root, old), new)
        again = move.apply_plan(self.instance, plan)
        self.assertEqual(len(again['resumed']), 2)
        self.assertEqual(len(moved_files.read(self.root)['moves']), 2)

    def test_plan_conflict_refuses_entire_apply(self):
        old = 'projects/alpha/notes/a.md'
        self.create(old, b'new')
        self.create('projects/alpha/work/a.md', b'other')
        self.create('projects/alpha/notes/b.png')
        plan = self.plan(md=[old])
        self.assertEqual(len(plan['conflicts']), 1)
        with self.assertRaises(ValueError):
            move.apply_plan(self.instance, plan)
        self.assertTrue((self.root / old).exists())
        self.assertTrue((self.root / 'projects/alpha/notes/b.png').exists())

    def test_identical_destination_removes_duplicate_and_records_redirect(self):
        old = 'projects/alpha/notes/a.md'
        new = 'projects/alpha/work/a.md'
        self.create(old)
        self.create(new)
        plan = self.plan(md=[old], all_non_md=False)
        self.assertEqual(plan['moves'][0]['action'], 'identical')
        result = move.apply_plan(self.instance, plan)
        self.assertEqual(result['identical'], [old])
        self.assertFalse((self.root / old).exists())
        self.assertEqual((self.root / new).read_bytes(), b'hello')
        self.assertEqual(moved_files.destination(self.root, old), new)

    def test_registered_document_refused_at_plan_and_after_plan(self):
        old = 'projects/alpha/notes/a.md'
        self.create(old)
        plan = self.plan(md=[old], all_non_md=False)
        self.register('notes/a.md')
        result = move.apply_plan(self.instance, plan)
        self.assertIn('registered', result['conflicts'][0]['reason'])
        self.assertTrue((self.root / old).exists())
        later = self.plan(md=[old], all_non_md=False)
        self.assertIn('registered', later['conflicts'][0]['reason'])
        with self.assertRaises(ValueError):
            move.apply_plan(self.instance, later)

    def test_changed_source_or_late_destination_conflicts_skip_only_affected_file(self):
        first, second, third = ('projects/alpha/notes/' + name for name in ('a.md', 'b.md', 'c.md'))
        for path in (first, second, third):
            self.create(path)
        plan = self.plan(md=[first, second, third], all_non_md=False)
        (self.root / first).write_bytes(b'changed')
        self.create('projects/alpha/work/b.md', b'conflicting')
        result = move.apply_plan(self.instance, plan)
        self.assertEqual(len(result['conflicts']), 2)
        self.assertEqual(result['moved'], [third])
        self.assertTrue((self.root / first).exists())
        self.assertTrue((self.root / second).exists())
        self.assertEqual((self.root / 'projects/alpha/work/b.md').read_bytes(), b'conflicting')

    def test_destination_appearing_during_rename_is_never_overwritten(self):
        old = 'projects/alpha/notes/a.md'
        new = 'projects/alpha/work/a.md'
        self.create(old)
        plan = self.plan(md=[old], all_non_md=False)
        real_rename = move._rename
        def race(source, target):
            self.create(new, b'different')
            return real_rename(source, target)
        with patch.object(move, '_rename', side_effect=race):
            result = move.apply_plan(self.instance, plan)
        self.assertEqual(len(result['conflicts']), 1)
        self.assertEqual((self.root / old).read_bytes(), b'hello')
        self.assertEqual((self.root / new).read_bytes(), b'different')

    def test_interrupted_after_rename_can_resume_and_write_map(self):
        old = 'projects/alpha/notes/a.md'
        self.create(old)
        plan = self.plan(md=[old], all_non_md=False)
        with patch.object(moved_files, 'append', side_effect=OSError('interrupted')):
            result = move.apply_plan(self.instance, plan)
        self.assertEqual(len(result['conflicts']), 1)
        self.assertFalse((self.root / old).exists())
        self.assertEqual(move.apply_plan(self.instance, plan)['resumed'], [old])
        self.assertEqual(moved_files.destination(self.root, old), 'projects/alpha/work/a.md')

    def test_recovery_lock_rejects_registration_writer_during_move(self):
        old = 'projects/alpha/notes/a.md'
        self.create(old)
        plan = self.plan(md=[old], all_non_md=False)
        admission = RecoveryAdmission(installation_lock=InstallationRecoveryLock(
            self.root / '.runtime/locks/recovery.lock'))
        real_rename = move._rename
        attempts = []
        def concurrent_registration(source, target):
            try:
                with admission.writer():
                    self.register('notes/a.md')
            except DomainError as exc:
                attempts.append((exc.code, exc.retryable))
            real_rename(source, target)
        with patch.object(move, '_rename', side_effect=concurrent_registration):
            result = move.apply_plan(self.instance, plan)
        self.assertEqual(attempts, [('maintenance', True)])
        self.assertEqual(result['moved'], [old])
        with closing(sqlite3.connect(self.dbpath)) as db, db:
            self.assertEqual(db.execute('SELECT count(*) FROM documents').fetchone()[0], 0)

    def test_symlink_source_is_a_conflict_and_never_followed(self):
        outside = Path(self.temp.name) / 'outside'
        outside.write_bytes(b'outside')
        (self.notes / 'link.png').symlink_to(outside)
        plan = self.plan()
        self.assertEqual(len(plan['conflicts']), 1)
        with self.assertRaises(ValueError):
            move.apply_plan(self.instance, plan)
        self.assertEqual(outside.read_bytes(), b'outside')

    def test_service_and_instance_symlinks_are_rewritten_after_their_targets_move(self):
        target = 'projects/alpha/notes/business/assets/logo.svg'
        self.create(target, b'svg')
        service_link = 'projects/alpha/notes/business/source/assets'
        instance_link = 'projects/alpha/notes/business/source/logo'
        for source, points_to in ((service_link, move.LEGACY_ROOT + '/projects/alpha/notes/business/assets'),
                                  (instance_link, str(self.root / target))):
            path = self.root / source
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(points_to)
        plan = self.plan()
        self.assertEqual(plan['conflicts'], [])
        self.assertEqual(len(plan['moves']), 3)
        result = move.apply_plan(self.instance, plan)
        self.assertEqual(len(result['moved']), 3)
        for old, expected in (
            (service_link, move.LEGACY_ROOT + '/projects/alpha/work/business/assets'),
            (instance_link, str(self.root / 'projects/alpha/work/business/assets/logo.svg')),
        ):
            new = old.replace('/notes/', '/work/', 1)
            self.assertFalse((self.root / old).is_symlink())
            self.assertEqual(os.readlink(self.root / new), expected)
            self.assertEqual(moved_files.destination(self.root, old), new)
        self.assertEqual((self.root / 'projects/alpha/work/business/assets/logo.svg').read_bytes(), b'svg')
        self.assertEqual(len(move.apply_plan(self.instance, plan)['resumed']), 3)

    def test_dangling_service_link_and_target_outside_notes_conflict(self):
        dangling = self.notes / 'dangling'
        dangling.symlink_to(move.LEGACY_ROOT + '/projects/alpha/notes/missing.png')
        outside = self.root / 'projects/alpha/work/existing.png'
        outside.parent.mkdir(parents=True)
        outside.write_bytes(b'existing')
        external = self.notes / 'outside'
        external.symlink_to(outside)
        plan = self.plan()
        self.assertEqual(len(plan['conflicts']), 2)
        with self.assertRaises(ValueError):
            move.apply_plan(self.instance, plan)
        self.assertTrue(dangling.is_symlink())
        self.assertTrue(external.is_symlink())

    def test_symlink_is_not_moved_when_a_target_file_is_not_in_the_plan_or_fails(self):
        self.create('projects/alpha/notes/assets/image.png', b'png')
        self.create('projects/alpha/notes/assets/keep.md')
        source = self.notes / 'assets-link'
        source.symlink_to(str(self.notes / 'assets'))
        blocked = self.plan()
        self.assertIn('not included', blocked['conflicts'][0]['reason'])
        (self.notes / 'assets/keep.md').unlink()
        plan = self.plan()
        self.assertEqual(plan['conflicts'], [])
        (self.notes / 'assets/image.png').write_bytes(b'changed')
        result = move.apply_plan(self.instance, plan)
        self.assertEqual(len(result['conflicts']), 2)
        self.assertTrue(source.is_symlink())
        self.assertFalse((self.root / 'projects/alpha/work/assets-link').is_symlink())

    def test_matching_link_already_at_destination_resumes_safely(self):
        self.create('projects/alpha/notes/assets/image.png', b'png')
        source = self.notes / 'assets-link'
        source.symlink_to(move.LEGACY_ROOT + '/projects/alpha/notes/assets')
        plan = self.plan()
        destination = self.root / 'projects/alpha/work/assets-link'
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.symlink_to(move.LEGACY_ROOT + '/projects/alpha/work/assets')
        result = move.apply_plan(self.instance, plan)
        self.assertEqual(result['identical'], ['projects/alpha/notes/assets-link'])
        self.assertFalse(source.is_symlink())
        self.assertEqual(os.readlink(destination), move.LEGACY_ROOT + '/projects/alpha/work/assets')


if __name__ == '__main__':
    unittest.main()
