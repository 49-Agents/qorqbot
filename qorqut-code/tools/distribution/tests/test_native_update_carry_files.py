"""The updater's backup and recovery with a stub new runtime."""
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock


SOURCE = Path(__file__).resolve().parents[1] / 'native_update_carry.py'
spec = importlib.util.spec_from_file_location('update_carry_test', SOURCE)
carry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(carry)

PATHS = ['operations/.runtime/operations.sqlite3', 'operations/.runtime/operations.sqlite3-wal',
         'operations/.runtime/operations.sqlite3-shm', 'operations/agentic', 'operations/.runtime/agentic', 'config']

STUB = '''\
#!/usr/bin/python3
import fcntl, json, os, sys, time
from pathlib import Path
root = Path.cwd()
mode = (root / 'mode').read_text()
command = sys.argv[5]
paths = json.loads((root / 'paths.json').read_text())
if command == 'plan':
    print('Test plan diagnostic.', file=sys.stderr, flush=True)
    result = {'needed': mode != 'none', 'backup': paths}
    print(json.dumps({'ok': True, 'result': result}), flush=True)
    sys.exit(0)
instance = root / 'instance'
print(json.dumps({'step': 'database'}), flush=True)
(instance / 'operations/.runtime/operations.sqlite3').write_bytes(b'changed database')
(instance / 'operations/.runtime/operations.sqlite3-wal').write_bytes(b'new wal')
(instance / 'operations/agentic/old.txt').unlink()
(instance / 'operations/agentic/new.txt').write_bytes(b'new file')
if mode.startswith('lock'):
    lock = open(instance / 'operations/.runtime/instance-lifetime.lock', 'a+')
    fcntl.flock(lock, fcntl.LOCK_EX)
    if os.fork() == 0:
        os.close(1)
        os.close(2)
        time.sleep(0.8)
        os._exit(0)
if mode in ('fail', 'lockfail'):
    print('Test apply diagnostic.', file=sys.stderr, flush=True)
    print(json.dumps({'ok': False, 'error': {'code': 'test', 'message': 'The test update failed.', 'details': {}}}), flush=True)
    sys.exit(1)
for step in ('instructions', 'agents', 'verify'):
    print(json.dumps({'step': step}), flush=True)
    if mode == 'verifyfail' and step == 'verify':
        print(json.dumps({'ok': False, 'error': {'code': 'test', 'message': 'The test update failed.', 'details': {}}}), flush=True)
        sys.exit(1)
print(json.dumps({'ok': True, 'result': {}}), flush=True)
'''


def tree(path):
    """Content, modes and link targets, without following links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return ('link', os.readlink(path))
    if stat.S_ISREG(info.st_mode):
        return ('file', mode, path.read_bytes())
    return ('directory', mode, {item.name: tree(item) for item in sorted(path.iterdir())})


class CarryFilesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='carry-files-', dir='/tmp')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.instance = self.root / 'instance'
        for name in ('operations/.runtime/agentic', 'operations/agentic/sub', 'config', '../.update-staging',
                     '../runtime/venv/bin'):
            (self.instance / name).mkdir(parents=True, exist_ok=True)
        self.write('operations/.runtime/operations.sqlite3', b'database', 0o600)
        self.write('operations/.runtime/agentic/state.sqlite3', b'instruction state', 0o640)
        self.write('operations/agentic/old.txt', b'old text', 0o640)
        self.write('operations/agentic/sub/inner.txt', b'inner', 0o600)
        self.write('config/agentic-layer.json', b'config', 0o600)
        (self.instance / 'operations/agentic/sub/link').symlink_to('/tmp/carry-outside-target')
        (self.root / 'paths.json').write_text(json.dumps(PATHS))
        (self.root / 'mode').write_text('fail')
        executable = self.root / 'runtime/venv/bin/python'
        executable.write_text(STUB)
        executable.chmod(0o700)
        self.lock = (self.instance / 'operations/.runtime/instance-lifetime.lock').open('a+')
        self.addCleanup(self.lock.close)
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def write(self, name, content, mode):
        path = self.instance / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)

    def snapshot(self):
        return {name: tree(self.instance / name) for name in PATHS}

    def backup(self):
        carry._backup(self.root, PATHS)
        return {'phase': 'carrying', 'carry': {'backup': carry.BACKUP, 'paths': list(PATHS)}}

    def mutate(self):
        self.write('operations/.runtime/operations.sqlite3', b'new database', 0o644)
        self.write('operations/.runtime/operations.sqlite3-wal', b'new wal', 0o600)
        (self.instance / 'operations/agentic/old.txt').unlink()
        self.write('operations/agentic/added.txt', b'added', 0o600)
        self.write('operations/agentic/sub/inner.txt', b'new inner', 0o644)
        self.write('config/new.tmp', b'temp', 0o600)

    def test_backup_restore_and_repeat_keep_existing_folders(self):
        before = self.snapshot()
        folders = {name: (self.instance / name).stat().st_ino for name in
                   ('operations/agentic', 'operations/agentic/sub', 'operations/.runtime/agentic', 'config')}
        record = self.backup()
        self.mutate()
        carry.restore(self.root, record)
        self.assertEqual(self.snapshot(), before)
        carry.restore(self.root, record)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(folders, {name: (self.instance / name).stat().st_ino for name in folders})

    def test_interrupted_restore_can_be_retried(self):
        before = self.snapshot()
        record = self.backup()
        self.mutate()
        with mock.patch.object(carry, '_fault_hook', side_effect=RuntimeError('interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                carry.restore(self.root, record)
        carry.restore(self.root, record)
        self.assertEqual(self.snapshot(), before)

    def test_unsafe_journal_manifest_and_lock_paths_refuse_before_writes(self):
        record = self.backup()
        self.mutate()
        before = self.snapshot()
        invalid = [
            {'backup': '../outside', 'paths': PATHS},
            {'backup': carry.BACKUP, 'paths': ['../outside']},
            {'backup': carry.BACKUP, 'paths': ['/tmp/outside']},
            {'backup': carry.BACKUP, 'paths': ['operations/.runtime/instance-lifetime.lock']},
            {'backup': carry.BACKUP, 'paths': ['operations/.runtime']},
            {'backup': carry.BACKUP, 'paths': ['operations/.runtime/locks']},
        ]
        for item in invalid:
            with self.subTest(item=item), self.assertRaises(ValueError):
                carry.restore(self.root, {'carry': item})
            self.assertEqual(self.snapshot(), before)
        manifest = self.root / carry.BACKUP / 'BACKUP.json'
        data = json.loads(manifest.read_text())
        data['entries'][0]['path'] = '../../outside'
        manifest.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            carry.restore(self.root, record)
        self.assertEqual(self.snapshot(), before)
        for paths in (["operations/.runtime/instance-lifetime.lock"], ['operations/.runtime'], ['operations/.runtime/locks']):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                carry._backup(self.root, paths)
        (self.root / 'paths.json').write_text(json.dumps(['operations/.runtime/instance-lifetime.lock']))
        record, _, _, run = self.run_update()
        with self.assertRaises(ValueError):
            run()
        self.assertEqual(record, {'phase': 'switched'})
        self.assertEqual(self.snapshot(), before)

    def test_import_with_isolated_system_python(self):
        code = ('import importlib.util; s=importlib.util.spec_from_file_location("carry", '
                'sys.argv[1]); m=importlib.util.module_from_spec(s); s.loader.exec_module(m)')
        subprocess.run([sys.executable, '-I', '-B', '-c', 'import sys; ' + code, str(SOURCE)], check=True,
                       capture_output=True, text=True)

    def test_low_disk_space_refuses_before_copy(self):
        usage = shutil._ntuple_diskusage(100, 99, 1)
        with mock.patch.object(carry.shutil, 'disk_usage', return_value=usage):
            with self.assertRaises(ValueError) as failure:
                carry._backup(self.root, PATHS)
        self.assertEqual(str(failure.exception), 'There is not enough free disk space to back up your data. '
                         'The update needs about 1 GB free.')
        self.assertFalse((self.root / carry.BACKUP).exists())

    def test_disk_space_requirement_rounds_up(self):
        usage = shutil._ntuple_diskusage(100, 99, 1)
        entries = [{'type': 'file', 'size': 1_000_000_000}]
        with mock.patch.object(carry.shutil, 'disk_usage', return_value=usage), \
                mock.patch.object(carry, '_snapshot', return_value=entries):
            with self.assertRaises(ValueError) as failure:
                carry._backup(self.root, PATHS)
        self.assertEqual(str(failure.exception), 'There is not enough free disk space to back up your data. '
                         'The update needs about 3 GB free.')
        self.assertFalse((self.root / carry.BACKUP).exists())

    def test_changed_backup_is_refused_without_touching_data(self):
        record = self.backup()
        self.mutate()
        before = self.snapshot()
        saved = self.root / carry.BACKUP / 'operations/agentic/old.txt'
        saved.write_bytes(b'changed backup')
        with self.assertRaises(ValueError):
            carry.restore(self.root, record)
        self.assertEqual(self.snapshot(), before)

    def staged_update(self):
        record = {'phase': 'switched'}
        saved, progress = [], []
        environment = dict(os.environ)
        def save(value):
            saved.append(json.loads(json.dumps(value)))
        def update(step, state):
            progress.append((step, state))
        return (record, saved, progress, lambda: carry.backup(self.root, environment, record, save, update),
                lambda: carry.run(self.root, environment, record, save, update, self.lock))

    def run_update(self):
        record, saved, progress, _, run = self.staged_update()
        return record, saved, progress, run

    def test_failed_apply_restores_and_resets_phase(self):
        before = self.snapshot()
        record, saved, progress, run = self.run_update()
        with self.assertRaisesRegex(ValueError, 'The test update failed') as failure:
            run()
        self.assertNotIn('Test apply diagnostic.', str(failure.exception))
        for name, message in (('carry-plan.log', 'Test plan diagnostic.'), ('carry-apply.log', 'Test apply diagnostic.')):
            path = self.root / '.update-staging' / name
            self.assertIn(message, path.read_text())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(record, {'phase': 'switched'})
        self.assertEqual([entry['phase'] for entry in saved], ['carrying', 'switched'])
        self.assertEqual(progress[-1], ('database', 'failed'))

    def test_failed_restore_keeps_the_carrying_record(self):
        record, saved, _, run = self.run_update()
        with mock.patch.object(carry, 'restore', side_effect=OSError('restore failed')):
            with self.assertRaises(carry.RestoreFailed):
                run()
        self.assertEqual(record['phase'], 'carrying')
        self.assertEqual([entry['phase'] for entry in saved], ['carrying'])

    def test_success_keeps_the_backup_for_final_checks(self):
        (self.root / 'mode').write_text('ok')
        record, saved, progress, run = self.run_update()
        self.assertTrue(run())
        self.assertEqual(record['phase'], 'carrying')
        self.assertEqual([entry['phase'] for entry in saved], ['carrying'])
        self.assertEqual(progress, [(step, state) for step in ('backup', 'database', 'instructions', 'agents')
                                    for state in ('running', 'done')] + [('verify', 'running')])

    def test_failed_verification_marks_the_step_failed(self):
        (self.root / 'mode').write_text('verifyfail')
        before = self.snapshot()
        record, _, progress, run = self.run_update()
        with self.assertRaisesRegex(ValueError, 'The test update failed'):
            run()
        self.assertEqual(progress, [(step, state) for step in ('backup', 'database', 'instructions', 'agents')
                                    for state in ('running', 'done')] + [('verify', 'running'), ('verify', 'failed')])
        self.assertEqual(record['phase'], 'switched')
        self.assertEqual(self.snapshot(), before)

    def test_no_work_skips_four_steps(self):
        (self.root / 'mode').write_text('none')
        before = self.snapshot()
        record, saved, progress, run = self.run_update()
        self.assertFalse(run())
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(record, {'phase': 'switched'})
        self.assertEqual(saved, [])
        self.assertEqual(progress, [(name, 'skipped') for name in ('backup', 'database', 'instructions', 'agents')])

    def test_backup_before_migration_saves_the_paths_and_changes_nothing(self):
        (self.root / 'mode').write_text('ok')
        before = self.snapshot()
        record, saved, progress, backup, _ = self.staged_update()
        backup()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(record['phase'], 'backed-up')
        self.assertEqual(record['carry'], {'backup': carry.BACKUP, 'paths': PATHS})
        self.assertEqual([entry['phase'] for entry in saved], ['backed-up'])
        self.assertEqual(progress, [('backup', 'running'), ('backup', 'done')])

    def test_run_after_backup_takes_no_second_backup(self):
        (self.root / 'mode').write_text('ok')
        record, saved, progress, backup, run = self.staged_update()
        with mock.patch.object(carry, '_backup', wraps=carry._backup) as taken:
            backup()
            self.assertTrue(run())
        self.assertEqual(taken.call_count, 1)
        self.assertEqual(record['phase'], 'carrying')
        self.assertEqual([entry['phase'] for entry in saved], ['backed-up', 'carrying'])
        self.assertEqual(progress, [('backup', 'running'), ('backup', 'done')]
                         + [(step, state) for step in ('database', 'instructions', 'agents')
                            for state in ('running', 'done')] + [('verify', 'running')])

    def test_no_work_after_backup_skips_three_steps_and_keeps_the_backup(self):
        (self.root / 'mode').write_text('none')
        before = self.snapshot()
        record, saved, progress, backup, run = self.staged_update()
        backup()
        self.assertFalse(run())
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(record['phase'], 'backed-up')
        self.assertEqual([entry['phase'] for entry in saved], ['backed-up'])
        self.assertEqual(progress, [('backup', 'running'), ('backup', 'done')]
                         + [(name, 'skipped') for name in ('database', 'instructions', 'agents')])

    def test_failed_apply_after_backup_leaves_the_restore_to_the_caller(self):
        before = self.snapshot()
        record, saved, _, backup, run = self.staged_update()
        backup()
        with self.assertRaisesRegex(ValueError, 'The test update failed'):
            run()
        self.assertNotEqual(self.snapshot(), before)
        self.assertEqual(record['phase'], 'carrying')
        self.assertEqual(record['carry']['backup'], carry.BACKUP)
        self.assertEqual([entry['phase'] for entry in saved], ['backed-up', 'carrying'])
        carry.restore(self.root, record)
        self.assertEqual(self.snapshot(), before)

    def private_folder(self, name, mode=0o700):
        folder = self.instance / name
        folder.mkdir(mode=mode, parents=True, exist_ok=True)
        for parent in (folder, *folder.parents):
            if parent == self.instance:
                break
            parent.chmod(mode)
        return folder

    def test_missing_private_folders_are_saved_as_their_topmost_missing_parent(self):
        listed = PATHS + ['private/extensions/treg', 'private/extensions/other', 'operations/context-graph',
                          'operations/.runtime/context']
        before = tree(self.instance)
        paths = carry._backup(self.root, listed)
        self.assertEqual([str(path) for path in paths],
                         PATHS + ['private', 'operations/context-graph', 'operations/.runtime/context'])
        manifest = json.loads((self.root / carry.BACKUP / 'BACKUP.json').read_text())
        kinds = {entry['path']: entry['type'] for entry in manifest['entries']}
        for name in ('private', 'operations/context-graph', 'operations/.runtime/context'):
            self.assertEqual(kinds[name], 'absent')
        self.assertFalse(any(name.startswith('private/') for name in kinds))
        record = {'phase': 'backed-up', 'carry': {'backup': carry.BACKUP, 'paths': [str(path) for path in paths]}}
        folder = self.private_folder('private/extensions/treg')
        self.write('private/extensions/treg/setup.json', b'new key', 0o600)
        self.write('operations/context-graph/note.txt', b'context', 0o600)
        self.write('operations/.runtime/context/state', b'state', 0o600)
        self.assertTrue(folder.exists())
        carry.restore(self.root, record)
        self.assertEqual(tree(self.instance), before)
        carry.restore(self.root, record)
        self.assertEqual(tree(self.instance), before)

    def test_a_missing_folder_below_an_existing_parent_leaves_the_parent_alone(self):
        self.private_folder('private')
        self.write('private/other', b'private data', 0o600)
        before = tree(self.instance)
        paths = carry._backup(self.root, PATHS + ['private/extensions/treg'])
        self.assertEqual([str(path) for path in paths], PATHS + ['private/extensions'])
        record = {'phase': 'backed-up', 'carry': {'backup': carry.BACKUP, 'paths': [str(path) for path in paths]}}
        self.private_folder('private/extensions/treg')
        self.write('private/extensions/treg/setup.json', b'new key', 0o600)
        carry.restore(self.root, record)
        self.assertEqual(tree(self.instance), before)
        self.assertEqual(stat.S_IMODE((self.instance / 'private').stat().st_mode), 0o700)

    def test_restore_keeps_modes_of_existing_private_files_and_folders(self):
        self.private_folder('private/extensions/treg')
        self.write('private/extensions/treg/setup.json', b'old key', 0o600)
        self.write('private/extensions/treg/settings.json', b'old settings', 0o600)
        before = tree(self.instance)
        paths = carry._backup(self.root, PATHS + ['private/extensions/treg'])
        self.assertIn('private/extensions/treg', [str(path) for path in paths])
        record = {'phase': 'backed-up', 'carry': {'backup': carry.BACKUP, 'paths': [str(path) for path in paths]}}
        self.write('private/extensions/treg/setup.json', b'changed', 0o644)
        (self.instance / 'private/extensions/treg/settings.json').unlink()
        (self.instance / 'private/extensions/treg').chmod(0o755)
        carry.restore(self.root, record)
        self.assertEqual(tree(self.instance), before)
        self.assertEqual(stat.S_IMODE((self.instance / 'private/extensions/treg/setup.json').stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.instance / 'private/extensions/treg').stat().st_mode), 0o700)

    def test_log_paths_do_not_follow_links(self):
        outside = self.root / 'outside.txt'
        outside.write_text('unchanged')
        for name in ('carry-plan.log', 'carry-apply.log'):
            with self.subTest(name=name):
                path = self.root / '.update-staging' / name
                path.unlink(missing_ok=True)
                path.symlink_to(outside)
                before = self.snapshot()
                record, _, _, run = self.run_update()
                with self.assertRaises(ValueError):
                    run()
                self.assertEqual(outside.read_text(), 'unchanged')
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(record['phase'], 'switched')
                path.unlink()
                backup = self.root / carry.BACKUP
                if backup.exists():
                    shutil.rmtree(backup)

    def test_lock_taken_after_success_or_failure_leaves_data_for_recovery(self):
        for mode in ('lockfail', 'lockok'):
            with self.subTest(mode=mode):
                if (self.root / carry.BACKUP).exists():
                    shutil.rmtree(self.root / carry.BACKUP)
                self.write('operations/.runtime/operations.sqlite3', b'database', 0o600)
                self.write('operations/agentic/old.txt', b'old text', 0o640)
                (self.root / 'mode').write_text(mode)
                record, saved, _, run = self.run_update()
                with mock.patch.object(carry, '_RELOCK_SECONDS', 0.05):
                    with self.assertRaisesRegex(carry.RestoreFailed, 'Another program'):
                        run()
                self.assertEqual(record['phase'], 'carrying')
                self.assertEqual([entry['phase'] for entry in saved], ['carrying'])
                self.assertEqual((self.instance / 'operations/.runtime/operations.sqlite3').read_bytes(), b'changed database')
                self.assertTrue((self.instance / 'operations/agentic/new.txt').exists())
                # Reacquire only after the stub's other process has released the lock.
                fcntl.flock(self.lock, fcntl.LOCK_EX)


if __name__ == '__main__':
    unittest.main()
