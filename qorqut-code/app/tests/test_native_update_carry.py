"""Offline native update against an installed instruction layer and store."""
from contextlib import closing, redirect_stderr, redirect_stdout
import gc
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
import tempfile
import unittest
from unittest import mock

from qorqut.agentic.installation import initialize_installation, open_installation, prepare_installation
from qorqut.agentic.provisioning import apply as provision
from qorqut.agentic.upgrade import apply_upgrade, prepare_upgrade, public_plan
from qorqut.bootstrap import native_update_carry as module
from qorqut.bootstrap.initialize import COMPONENT_SOURCES, RECEIPT, seed_instance
from qorqut.extensions import NO_EXTENSIONS
from qorqut.instance_paths import InstancePaths
from qorqut.migration import upgrade
from qorqut.service.ownership import InstanceOwnership
from qorqut.source_snapshot import component_digest, validate_export
from qorqut_agentic import AgenticLayer
from qorqut_operations.storage.database import Database

REPOSITORY = Path(__file__).resolve().parents[3]
EXPORTOR = REPOSITORY / 'qorqut-code/tools/export-unified.py'
FILES = REPOSITORY / 'qorqut-code/tools/distribution/native_update_carry.py'
MANAGED = 'operations/agentic-management/bootstrap.md'
EDITABLE = 'user-preferences/SKILL.md'
PROTECTED = 'operations/agentic-management/instructions/onboarding-openrouter.md'
ATTRIBUTION = {'actor_kind': 'human', 'actor_id': 'owner-test', 'reason': 'Change a preference'}


def load_files():
    spec = importlib.util.spec_from_file_location('carry_files_for_instance_test', FILES)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def receipt(prepared):
    manifest, digest = validate_export(prepared / 'src')
    (prepared / RECEIPT).write_text(json.dumps({'format': 1, 'state': 'prepared-not-configured',
                                                 'source_components': manifest['components'],
                                                 'source_manifest_sha256': digest}))
    (prepared / 'PAYLOAD.json').write_text(json.dumps({'version': '9.9.9'}))


def refresh_manifest(export):
    path = export / 'SOURCE-MANIFEST.json'
    manifest = json.loads(path.read_text())
    for component in manifest['components']:
        component['snapshot_sha256'] = component_digest(export, component, manifest['components'])
    path.write_text(json.dumps(manifest, indent=2) + '\n')


def instance_files(root):
    """All instance entries except the two locks the updater must not restore."""
    root = Path(root)
    entries = {}
    for directory, folders, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        if parent.relative_to(root).as_posix() == 'operations/.runtime':
            folders[:] = [name for name in folders if name != 'locks']
            files = [name for name in files if name != 'instance-lifetime.lock']
        for name in [*folders, *files]:
            path = parent / name
            info = path.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                kind = 'link'
                sha = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
            elif stat.S_ISREG(info.st_mode):
                kind = 'file'
                with path.open('rb') as stream:
                    sha = hashlib.file_digest(stream, 'sha256').hexdigest()
            elif stat.S_ISDIR(info.st_mode):
                kind, sha = 'directory', None
            else:
                kind, sha = f'other:{stat.S_IFMT(info.st_mode)}', None
            entries[path.relative_to(root).as_posix()] = (kind, mode, sha)
    return entries


class ProtocolTests(unittest.TestCase):
    def run_plan(self, failure):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(module, 'plan', side_effect=failure), redirect_stdout(stdout), redirect_stderr(stderr):
            status = module.main(['plan', '--prepared-root', '/tmp/prepared', '--instance-root', '/tmp/instance'])
        return status, json.loads(stdout.getvalue().splitlines()[-1]), stderr.getvalue()

    def test_unexpected_error_keeps_details_on_stderr(self):
        status, result, stderr = self.run_plan(RuntimeError('diagnostic for test'))
        self.assertEqual(status, 1)
        self.assertEqual(result['error']['code'], 'update_failed')
        self.assertNotIn('diagnostic for test', result['error']['message'])
        self.assertIn('Traceback', stderr)
        self.assertIn('RuntimeError: diagnostic for test', stderr)

    def test_refusal_with_a_cause_keeps_the_cause_on_stderr(self):
        def refused(*_args):
            try:
                raise ValueError('test cause')
            except ValueError as exc:
                raise module.Refused('store_refused', 'The database could not be opened.') from exc
        status, result, stderr = self.run_plan(refused)
        self.assertEqual(status, 1)
        self.assertEqual(result['error']['code'], 'store_refused')
        self.assertIn('ValueError: test cause', stderr)
        self.assertNotIn('test cause', result['error']['message'])


class CarryFixture(unittest.TestCase):
    HAS_PRIOR_UPDATE = False

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='carry-real-', dir='/tmp')
        cls.addClassCleanup(cls.temp.cleanup)
        base = Path(cls.temp.name).resolve()
        initial = base / 'old'
        cls.old = initial
        cls.new = base / 'new'
        initial.mkdir()
        cls.new.mkdir()
        spec = importlib.util.spec_from_file_location('export_for_carry', EXPORTOR)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        commit = subprocess.run(['git', '-C', str(REPOSITORY), 'rev-parse', 'HEAD'],
                                capture_output=True, text=True, check=True).stdout.strip()
        exporter.export(REPOSITORY, commit, initial / 'src')
        source = initial / 'src'
        if cls.HAS_PRIOR_UPDATE:
            previous = base / 'previous'
            previous.mkdir()
            shutil.copytree(source, previous / 'src', symlinks=True)
            earlier = previous / 'src/qorqut-agentic/src/qorqut_agentic/resources/defaults' / MANAGED
            earlier.write_bytes(earlier.read_bytes() + b'\nEarlier guidance for this test.\n')
            refresh_manifest(previous / 'src')
            source = previous / 'src'
        shutil.copytree(source, cls.new / 'src', symlinks=True)
        changed = cls.new / 'src/qorqut-agentic/src/qorqut_agentic/resources/defaults' / MANAGED
        changed.write_bytes(changed.read_bytes() + b'\nUpdated guidance for this test.\n')
        refresh_manifest(cls.new / 'src')
        receipt(cls.old)
        receipt(cls.new)
        cls.root = base / 'installed'
        cls.root.mkdir()
        instance = cls.root / 'instance'
        instance.mkdir(mode=0o700)
        manifest, _ = validate_export(initial / 'src')
        sources = {item['name']: item['destination'] for item in manifest['components']}
        components = {name: (initial / 'src' / sources[source] / suffix).resolve()
                      for name, (source, suffix) in COMPONENT_SOURCES.items()}
        cls.paths = InstancePaths(instance, components)
        initialize_installation(cls.paths, prepare_installation(initial / 'src', ()))
        (instance / 'config/extensions.json').write_text('{"extensions": []}\n')
        os.chmod(instance / 'config/extensions.json', 0o600)
        seeded = seed_instance(cls.paths, initial / 'src', NO_EXTENSIONS, 'Owner')
        provision(cls.paths)
        (cls.root / '.update-staging').mkdir(mode=0o700)
        if cls.HAS_PRIOR_UPDATE:
            owner = InstanceOwnership(cls.paths).acquire()
            try:
                prior_plan = prepare_upgrade(cls.paths, previous / 'src')
                if not prior_plan['complete'] or prior_plan['conflicts']:
                    raise AssertionError('Could not prepare the earlier managed update')
                apply_upgrade(cls.paths, public_plan(prior_plan), attribution={'actor_kind': 'human',
                              'actor_id': seeded['owner_principal_id'], 'reason': 'Earlier test update'})
            finally:
                owner.release()
        cls.carry = load_files()
        cls.carry._backup(cls.root, list(module.BACKUP_PATHS))
        (cls.root / cls.carry.BACKUP).rename(cls.root / '.update-staging/baseline')
        cls.baseline = {'phase': 'carrying', 'carry': {'backup': cls.carry.BACKUP,
                                                       'paths': list(module.BACKUP_PATHS)}}

    def setUp(self):
        gc.collect()
        target = self.root / self.carry.BACKUP
        if target.exists():
            shutil.rmtree(target)
        baseline = self.root / '.update-staging/baseline'
        baseline.rename(target)
        try:
            self.carry.restore(self.root, self.baseline)
        finally:
            target.rename(baseline)

    def base_store(self):
        owner = InstanceOwnership(self.paths).acquire()
        try:
            with closing(sqlite3.connect(self.paths.database, isolation_level=None)) as connection:
                upgrade.revert(connection, NO_EXTENSIONS, to='base', discard_rows=True)
        finally:
            owner.release()

    def cli(self, command, prepared=None):
        output = io.StringIO()
        with redirect_stdout(output):
            status = module.main([command, '--prepared-root', str(prepared or self.new),
                                  '--instance-root', str(self.paths.instance_root)])
        lines = [json.loads(line) for line in output.getvalue().splitlines()]
        return status, lines

    def wal(self):
        database = self.paths.agentic_runtime / 'state.sqlite3'
        connection = sqlite3.connect(database)
        value = connection.execute("SELECT value FROM meta WHERE key='initialized_at'").fetchone()[0]
        connection.execute("UPDATE meta SET value = ? WHERE key='initialized_at'", (value + '-test',))
        connection.commit()
        connection.execute("UPDATE meta SET value = ? WHERE key='initialized_at'", (value,))
        connection.commit()
        wal = database.with_name(database.name + '-wal')
        self.assertGreater(wal.stat().st_size, 0)
        saved_database, saved_wal = database.read_bytes(), wal.read_bytes()
        connection.close()
        database.write_bytes(saved_database)
        wal.write_bytes(saved_wal)
        database.with_name(database.name + '-shm').unlink(missing_ok=True)
        return database, wal


class RealCarryTests(CarryFixture):
    HAS_PRIOR_UPDATE = True

    def test_upgrade_and_restore_open_with_real_identity_checks(self):
        self.base_store()
        original = (self.paths.agentic_root / MANAGED).read_bytes()
        binding = json.loads((self.paths.instance_root / 'config/agentic-layer.json').read_text())
        self.assertIn('managed_upgrade', binding)
        directories = (self.paths.agentic_root, self.paths.agentic_root / '.git', self.paths.agentic_runtime)
        identities = [(path.stat().st_dev, path.stat().st_ino) for path in directories]
        status, lines = self.cli('plan')
        self.assertEqual(status, 0, lines)
        wanted = lines[-1]['result']
        self.assertTrue(wanted['needed'])
        self.assertEqual(wanted['database']['store'], 'base')
        self.assertTrue(wanted['database']['pending'])
        self.assertGreater(wanted['instructions']['changes'], 0)
        carry = load_files()
        carry._backup(self.root, wanted['backup'])
        record = {'phase': 'carrying', 'carry': {'backup': carry.BACKUP, 'paths': wanted['backup']}}
        before = instance_files(self.paths.instance_root)
        status, lines = self.cli('apply')
        self.assertEqual(status, 0, lines)
        self.assertEqual([item['step'] for item in lines[:-1]], ['database', 'instructions', 'agents', 'verify'])
        self.assertTrue(lines[-1]['ok'])
        self.assertIn(b'Updated guidance for this test.', (self.paths.agentic_root / MANAGED).read_bytes())
        open_installation(self.paths, ())
        status, lines = self.cli('plan')
        self.assertEqual((status, lines[-1]['result']), (0, {'needed': False}))
        carry.restore(self.root, record)
        after = instance_files(self.paths.instance_root)
        changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
        self.assertEqual(changed, [])
        self.assertEqual((self.paths.agentic_root / MANAGED).read_bytes(), original)
        self.assertEqual(identities, [(path.stat().st_dev, path.stat().st_ino) for path in directories])
        open_installation(self.paths, ())
        with closing(sqlite3.connect(self.paths.database)) as connection:
            self.assertEqual(upgrade.inspect(connection, NO_EXTENSIONS)['store'], 'base')
        database = Database(self.paths.database, assembly=upgrade.chain(NO_EXTENSIONS, tables=())[0][0]).open_existing()
        database.close()


if __name__ == '__main__':
    unittest.main()
