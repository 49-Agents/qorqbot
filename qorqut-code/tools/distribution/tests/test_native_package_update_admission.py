"""Update admission and recovery against a temporary package and instance."""
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock

import native_update
import native_update_carry


SOURCES = Path(__file__).resolve().parents[1]
LAYER = SOURCES.parents[2] / 'qorqut-system/src/qorqut_system'
PATHS = [
    'operations/.runtime/operations.sqlite3', 'operations/.runtime/operations.sqlite3-wal',
    'operations/.runtime/operations.sqlite3-shm', 'operations/agentic', 'operations/.runtime/agentic',
    'operations/.runtime/agentic-verified', 'config', 'operations/.runtime/artifacts',
    'private/extensions/treg', 'operations/context-graph', 'operations/.runtime/context',
]
COMPARED = (
    'config', 'private', 'operations/.runtime/operations.sqlite3', 'operations/.runtime/operations.sqlite3-wal',
    'operations/.runtime/operations.sqlite3-shm', 'operations/agentic', 'operations/.runtime/agentic',
    'operations/.runtime/agentic-verified', 'operations/context-graph', 'operations/.runtime/context',
)
PARENTS = ('', 'operations', 'operations/.runtime')
KEY = '-'.join(('made', 'up', 'treg', 'key', 'for', 'tests'))

LAUNCHER = '''\
import json, os, sys, time
from pathlib import Path
TREG_FACTORY = 'qorqut_treg.extension:create'
OPENROUTER_FACTORY = 'qorqut_openrouter.extension:create'
WHATSAPP_FACTORY = 'qorqut_whatsapp.extension:create'
TELEGRAM_FACTORY = 'qorqut_telegram.extension:create'
GOOGLE_FACTORY = 'qorqut_google.extension:create'
SLACK_FACTORY = 'qorqut_slack.extension:create'
FASTMAIL_FACTORY = 'qorqut_fastmail.extension:create'
def read_json(path): return json.loads(Path(path).read_text())
def save_json(path, value): Path(path).write_text(json.dumps(value))
def installation_processes(root): return []
def require_completed_extension_installs(runtime): pass
def environment(root, home): return dict(os.environ)
def require_no_terminal_agents(root, env): pass
def stop_managed_hosts(root, env): pass
def stop_agent_browsers(root): pass
def verify(runtime): return read_json(Path(runtime) / 'PAYLOAD.json')
def event(root, name):
    with (root / 'events').open('a') as stream: stream.write(name + '\\n')
def prepare(root, env):
    event(root, 'prepare')
    if (root / 'pause-prepare').exists():
        (root / 'prepare-started').touch()
        deadline = time.monotonic() + 15
        while not (root / 'prepare-continue').exists() and time.monotonic() < deadline: time.sleep(.02)
def initialize_check(root, env): return read_json(root / 'instance/config/initialization-receipt.json')
def migrate_instance(root, env):
    event(root, 'migrate')
    instance = root / 'instance'
    (instance / 'operations/context-graph').mkdir(parents=True, exist_ok=True)
    (instance / 'operations/.runtime/context').mkdir(parents=True, exist_ok=True)
    sys.path[:0] = json.loads(os.environ['TEST_MODULE_PATH'])
    from qorqut.bootstrap.treg_carry_over import carry_over
    carry_over(instance)
    if (root / 'mode').read_text() == 'migrate-fail': raise RuntimeError('migration failed')
    return initialize_check(root, env)
def initialize(root, env):
    initialize_check(root, env)
    return migrate_instance(root, env)
'''

RUNNER = '''\
import json, os, sys
from pathlib import Path
root = Path.cwd()
args = sys.argv[1:]
def event(name):
    with (root / 'events').open('a') as stream: stream.write(name + '\\n')
mode = (root / 'mode').read_text()
if 'qorqut.bootstrap.native_update_check' in args:
    event('check')
    count = (root / 'check-count')
    value = int(count.read_text()) + 1 if count.exists() else 1
    count.write_text(str(value))
    if mode in ('check-fail', 'check-fail-nocarry'): sys.exit(1)
    sys.exit(0)
if 'qorqut.bootstrap.native_update_carry' in args:
    command = next((item for item in args if item in ('plan', 'apply')), None)
    event(command)
    paths = json.loads(os.environ['TEST_BACKUP_PATHS'])
    if command == 'plan':
        if mode == 'plan-refuse':
            print(json.dumps({'ok': False, 'error': {'code': 'test', 'message': 'The update was refused.', 'details': {}}}))
            sys.exit(1)
        print(json.dumps({'ok': True, 'result': {'needed': mode in ('carry', 'check-fail'), 'backup': paths}}))
    elif command == 'apply':
        for step in ('database', 'instructions', 'agents', 'verify'):
            print(json.dumps({'step': step}), flush=True)
            if step == 'database':
                (root / 'instance/config/carry-created').write_text('changed')
                (root / 'instance/operations/agentic/state').write_bytes(b'changed by the carry')
                (root / 'instance/operations/.runtime/agentic/state').unlink()
        print(json.dumps({'ok': True, 'result': {}}), flush=True)
    else: sys.exit(2)
    sys.exit(0)
sys.exit(2)
'''


def tree(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISREG(info.st_mode):
        return ('file', mode, path.read_bytes())
    if stat.S_ISLNK(info.st_mode):
        return ('link', os.readlink(path))
    return ('directory', mode, {item.name: tree(item) for item in sorted(path.iterdir())})


class PowerCut(BaseException):
    pass


class AdmissionFlowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='update-admission-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / 'instance'
        self.runtime = self.root / 'runtime'
        self.runtime.mkdir()
        (self.root / '.run').mkdir(mode=0o700)
        for directory in ('config', 'operations/.runtime', 'home', 'private'):
            (self.instance / directory).mkdir(mode=0o700, parents=True, exist_ok=True)
        self.instance.chmod(0o700)
        self.target = ['core', 1, 'a' * 64]
        (self.runtime / 'PAYLOAD.json').write_text(json.dumps({'version': 'old', 'schema_target': self.target}))
        (self.runtime / 'launch.py').write_text(LAUNCHER)
        shutil.copy2(SOURCES / 'native_update.py', self.runtime / 'update.py')
        shutil.copy2(SOURCES / 'native_update_carry.py', self.runtime / 'update_carry.py')
        shutil.copytree(LAYER, self.runtime / 'src/qorqut-system/src/qorqut_system',
                        ignore=shutil.ignore_patterns('__pycache__'))
        (self.root / 'qorqbot').write_text('old launcher\n')
        self.config = self.instance / 'config/extensions.json'
        self.config.write_text(json.dumps({'extensions': [{'factory': 'qorqut_treg.extension:create',
                                                           'config': {'lookup_ceiling_usd': 0.25}}]}))
        self.config.chmod(0o600)
        key = self.instance / 'config/treg-key'
        key.write_text(KEY + '\n')
        key.chmod(0o600)
        receipt = {'state': 'initialized', 'instance_root': str(self.instance), 'components': {}}
        (self.instance / 'config/initialization-receipt.json').write_text(json.dumps(receipt))
        (self.instance / 'private/other').write_bytes(b'private data')
        (self.instance / 'private/other').chmod(0o600)
        for name in ('operations/agentic', 'operations/.runtime/agentic', 'operations/.runtime/agentic-verified'):
            (self.instance / name).mkdir(mode=0o700, parents=True)
            (self.instance / name / 'state').write_bytes(b'agentic data')
            (self.instance / name / 'state').chmod(0o600)
        with sqlite3.connect(self.instance / 'operations/.runtime/operations.sqlite3') as db:
            db.execute('CREATE TABLE target_identity (id TEXT, name TEXT, version INTEGER, digest TEXT)')
            db.execute('INSERT INTO target_identity VALUES (?, ?, ?, ?)', ('target', *self.target))
        (self.instance / 'operations/.runtime/instance-lifetime.lock').touch()
        (self.root / 'mode').write_text('none')
        (self.root / 'runner.py').write_text(RUNNER)
        self.archive = self.root / 'candidate.tar.gz'
        self.make_archive()
        self.env = {'TEST_MODULE_PATH': json.dumps(sys.path), 'TEST_BACKUP_PATHS': json.dumps(PATHS)}

    def make_archive(self):
        python = '#!/bin/sh\nexec ' + json.dumps(sys.executable) + ' -B ' + json.dumps(str(self.root / 'runner.py')) + ' "$@"\n'
        entries = (
            ('runtime/PAYLOAD.json', json.dumps({'version': 'new', 'schema_target': self.target}), 0o600),
            ('runtime/launch.py', LAUNCHER, 0o600),
            ('runtime/update.py', (SOURCES / 'native_update.py').read_text(), 0o600),
            ('runtime/update_carry.py', (SOURCES / 'native_update_carry.py').read_text(), 0o600),
            ('runtime/venv/bin/python', python, 0o700),
            ('qorqbot', 'new launcher\n', 0o700),
        )
        with tarfile.open(self.archive, 'w:gz') as tar:
            for name, value, mode in entries:
                data = value.encode()
                member = tarfile.TarInfo('qorqbot/' + name)
                member.size, member.mode = len(data), mode
                tar.addfile(member, io.BytesIO(data))
            for source in sorted(LAYER.rglob('*.py')):
                data = source.read_bytes()
                member = tarfile.TarInfo('qorqbot/runtime/src/qorqut-system/src/qorqut_system/' +
                                         source.relative_to(LAYER).as_posix())
                member.size, member.mode = len(data), 0o600
                tar.addfile(member, io.BytesIO(data))
        self.digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def snapshot(self):
        compared = {name: tree(self.instance / name) for name in COMPARED}
        compared['parents'] = {name: stat.S_IMODE((self.instance / name).stat().st_mode) for name in PARENTS}
        return compared

    def events(self):
        return (self.root / 'events').read_text().splitlines()

    def journal_phase(self):
        return json.loads((self.root / '.run/update.json').read_text())['phase']

    def update(self, carry=None):
        with mock.patch.object(native_update, '__file__', str(self.runtime / 'update.py')), \
                mock.patch.dict(os.environ, self.env), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            if carry is None:
                return native_update.main([str(self.archive), '--sha256', self.digest])
            with mock.patch.object(native_update, 'load_carry', return_value=carry):
                return native_update.main([str(self.archive), '--sha256', self.digest])

    def recover(self):
        with mock.patch.object(native_update, '__file__', str(self.runtime / 'update.py')), \
                mock.patch.dict(os.environ, self.env), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return native_update.main(['--recover'])

    def assert_old(self, before):
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(json.loads((self.runtime / 'PAYLOAD.json').read_text())['version'], 'old')
        self.assertEqual((self.root / 'qorqbot').read_text(), 'old launcher\n')

    def test_refused_plan_does_not_change_legacy_data(self):
        before = self.snapshot()
        (self.root / 'mode').write_text('plan-refuse')
        with self.assertRaises(ValueError):
            self.update()
        self.assert_old(before)
        self.assertEqual(self.events(), ['prepare', 'plan'])
        self.assertEqual(self.journal_phase(), 'restored-before-start')

    def test_failed_migration_restores_bytes_and_modes(self):
        folder = self.instance / 'private/extensions/treg'
        folder.mkdir(mode=0o700, parents=True)
        (folder / 'existing').write_bytes(b'existing private data')
        (folder / 'existing').chmod(0o600)
        before = self.snapshot()
        (self.root / 'mode').write_text('migrate-fail')
        with self.assertRaises(subprocess.CalledProcessError):
            self.update()
        self.assert_old(before)
        self.assertEqual(self.events(), ['prepare', 'plan', 'migrate'])
        self.assertEqual(self.journal_phase(), 'restored-before-start')

    def test_failed_final_check_restores_everything_after_carry(self):
        before = self.snapshot()
        (self.root / 'mode').write_text('check-fail')
        with self.assertRaises(subprocess.CalledProcessError):
            self.update()
        self.assert_old(before)
        self.assertEqual(self.events(), ['prepare', 'plan', 'migrate', 'plan', 'apply', 'check'])
        self.assertEqual(self.journal_phase(), 'restored-before-start')

    def test_failed_final_check_without_carry_restores_the_backup(self):
        before = self.snapshot()
        (self.root / 'mode').write_text('check-fail-nocarry')
        with self.assertRaises(subprocess.CalledProcessError):
            self.update()
        self.assert_old(before)
        self.assertEqual(self.events(), ['prepare', 'plan', 'migrate', 'plan', 'check'])
        self.assertEqual(self.journal_phase(), 'restored-before-start')

    def test_a_private_folder_made_by_the_migration_is_removed_again(self):
        shutil.rmtree(self.instance / 'private')
        before = self.snapshot()
        self.assertIsNone(before['private'])
        (self.root / 'mode').write_text('migrate-fail')
        with self.assertRaises(subprocess.CalledProcessError):
            self.update()
        self.assert_old(before)
        self.assertFalse((self.instance / 'private').exists())
        self.assertEqual(self.journal_phase(), 'restored-before-start')

    def test_failed_backup_does_not_change_instance(self):
        before = self.snapshot()
        with mock.patch.object(native_update_carry, '_backup', side_effect=OSError('disk write failed')):
            with self.assertRaises(OSError):
                self.update(carry=native_update_carry)
        self.assert_old(before)
        self.assertEqual(self.events(), ['prepare', 'plan'])
        self.assertEqual(self.journal_phase(), 'restored-before-start')

    def test_success_and_two_normal_starts_do_not_repeat_carry(self):
        self.assertEqual(self.update(), 0)
        self.assertEqual(json.loads((self.root / '.run/update.json').read_text())['phase'], 'complete')
        self.assertEqual(json.loads(self.config.read_text()), {'extensions': []})
        folder = self.instance / 'private/extensions/treg'
        self.assertEqual(json.loads((folder / 'setup.json').read_text()), {'key': KEY})
        self.assertEqual(json.loads((folder / 'settings.json').read_text()), {'lookup_ceiling_usd': 0.25})
        self.assertFalse((self.instance / 'config/treg-key').exists())
        events = (self.root / 'events').read_text().splitlines()
        self.assertLess(events.index('plan'), events.index('migrate'))
        self.assertLess(events.index('migrate'), events.index('check'))
        self.assertEqual(events.count('check'), 1)
        before = self.snapshot()
        launcher = native_update.load_launcher(self.runtime)
        with mock.patch.dict(os.environ, self.env):
            launcher.initialize(self.root, dict(os.environ))
            launcher.initialize(self.root, dict(os.environ))
        self.assertEqual(self.snapshot(), before)

    def test_interrupted_phases_restore_and_recover_again_changes_nothing(self):
        for phase in ('prepared', 'switched', 'backed-up', 'carrying'):
            with self.subTest(phase=phase):
                if phase != 'prepared':
                    self.tearDown()
                    self.setUp()
                (self.root / 'mode').write_text('carry')
                before = self.snapshot()
                launcher = native_update.load_launcher(self.runtime)
                original_save = launcher.save_json
                fired = []
                def interrupted_save(path, value):
                    original_save(path, value)
                    if Path(path).name == 'update.json' and value.get('phase') == phase and not fired:
                        fired.append(phase)
                        raise PowerCut()
                with mock.patch.object(launcher, 'save_json', side_effect=interrupted_save), \
                        mock.patch.object(native_update, 'load_launcher', return_value=launcher), \
                        mock.patch.object(native_update, 'restore_runtime', side_effect=PowerCut), \
                        mock.patch.object(native_update_carry, 'restore', side_effect=PowerCut):
                    with self.assertRaises(PowerCut):
                        self.update(carry=native_update_carry)
                self.assertEqual(fired, [phase])
                self.assertEqual(self.recover(), 0)
                self.assert_old(before)
                with self.assertRaisesRegex(ValueError, 'There is no recorded update to recover'):
                    self.recover()
                self.assert_old(before)

    def test_a_cut_after_the_migration_in_the_backed_up_phase_is_restored_by_recover(self):
        before = self.snapshot()
        real_run = subprocess.run

        def cut_after_migration(command, *args, **kwargs):
            result = real_run(command, *args, **kwargs)
            if any('migrate_instance' in str(part) for part in command):
                raise PowerCut()
            return result

        with mock.patch.object(subprocess, 'run', side_effect=cut_after_migration), \
                mock.patch.object(native_update, 'restore_runtime', side_effect=PowerCut), \
                mock.patch.object(native_update_carry, 'restore', side_effect=PowerCut):
            with self.assertRaises(PowerCut):
                self.update(carry=native_update_carry)
        self.assertEqual(self.journal_phase(), 'backed-up')
        self.assertNotEqual(self.snapshot(), before)
        self.assertEqual(self.recover(), 0)
        self.assert_old(before)
        with self.assertRaisesRegex(ValueError, 'There is no recorded update to recover'):
            self.recover()
        self.assert_old(before)

    def test_a_second_updater_is_refused_by_the_lock(self):
        (self.root / 'pause-prepare').touch()
        command = [sys.executable, '-B', str(self.runtime / 'update.py'), str(self.archive), '--sha256', self.digest]
        env = {**os.environ, **self.env}
        first = subprocess.Popen(command, cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: first.poll() is None and first.kill())
        try:
            deadline = time.monotonic() + 10
            while not (self.root / 'prepare-started').exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue((self.root / 'prepare-started').exists())
            before = self.snapshot()
            second = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(second.returncode, 0)
            self.assertEqual(self.snapshot(), before)
        finally:
            (self.root / 'prepare-continue').touch()
            first.communicate(timeout=15)
