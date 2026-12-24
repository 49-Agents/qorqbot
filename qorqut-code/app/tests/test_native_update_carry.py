"""Offline native update against an installed instruction layer and store."""
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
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
import sys
import tempfile
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut.agentic.installation import open_installation
from qorqut.agentic.provisioning import apply as provision
from qorqut.agentic.upgrade import apply_upgrade, prepare_upgrade, public_plan
from qorqut.bootstrap import native_update_carry as module
from qorqut.bootstrap.initialize import RECEIPT
from qorqut.extensions import NO_EXTENSIONS
from qorqut.migration import retire_permanent_workers, upgrade
from qorqut.service.ownership import InstanceOwnership
from qorqut.source_snapshot import component_digest, validate_export
from qorqut_agentic import AgenticLayer
from qorqut_operations.storage.database import Database

REPOSITORY = Path(__file__).resolve().parents[3]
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
        commit = subprocess.run(['git', '-C', str(REPOSITORY), 'rev-parse', 'HEAD'],
                                capture_output=True, text=True, check=True).stdout.strip()
        from instance_template import export_copy, seeded_instance
        export_copy(REPOSITORY, commit, initial / 'src')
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
        cls.paths, seeded = seeded_instance(instance, initial / 'src', repository=REPOSITORY, commit=commit,
                                            source_export=initial / 'src')
        (instance / 'config/extensions.json').write_text('{"extensions": []}\n')
        os.chmod(instance / 'config/extensions.json', 0o600)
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
        paths = cls.carry._backup(cls.root, list(module.BACKUP_PATHS))
        (cls.root / cls.carry.BACKUP).rename(cls.root / '.update-staging/baseline')
        cls.baseline = {'phase': 'carrying', 'carry': {'backup': cls.carry.BACKUP,
                                                       'paths': [str(path) for path in paths]}}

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

    def test_worker_is_retired_before_instruction_and_package_adoption(self):
        worker = '5a6b7c8d-0000-4000-8000-000000000011'
        folder = self.paths.agent_workspace(worker)
        folder.mkdir(parents=True)
        (folder / 'work.txt').write_text('Retain this work')
        self.addCleanup(shutil.rmtree, self.paths.instance_root / 'archive', True)
        owner = InstanceOwnership(self.paths).acquire()
        try:
            with closing(sqlite3.connect(self.paths.database, isolation_level=None)) as connection:
                upgrade.revert(connection, NO_EXTENSIONS, to='session_schedules', discard_rows=True)
                connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) "
                                   "VALUES(?,'agent','Former worker','now','now')", (worker,))
                connection.execute("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,status,profile_json,created_at,updated_at) "
                                   "VALUES(?,?,?,?,'active',?,'now','now')",
                                   (worker, worker, 'former-worker', str(folder), json.dumps({
                                       'role': {'id': 'global-worker'}, 'scope': {'kind': 'ecosystem'}, 'status': 'active'})))
        finally:
            owner.release()

        adopt = module._adopt
        def check_retired(*args):
            with closing(sqlite3.connect(self.paths.database)) as connection:
                self.assertEqual(connection.execute('SELECT status FROM agent_profiles WHERE agent_id=?', (worker,)).fetchone(),
                                 ('retired',))
            return adopt(*args)

        with mock.patch.object(module, '_adopt', side_effect=check_retired):
            status, lines = self.cli('apply')
        self.assertEqual(status, 0, lines)
        self.assertEqual([item['step'] for item in lines[:-1]], ['database', 'instructions', 'agents', 'verify'])
        # The update can still be taken back, so the folder moves only at the first start of the new version.
        self.assertEqual((folder / 'work.txt').read_text(), 'Retain this work')
        with closing(sqlite3.connect(self.paths.database)) as connection:
            store = mock.Mock(read=lambda: nullcontext(mock.Mock(connection=connection)))
            self.assertEqual(retire_permanent_workers.finish_moves_at_start(store, self.paths), [])
        self.assertFalse(folder.exists())
        archived = list((self.paths.instance_root / 'archive').glob('permanent-workers-*/folders/*/work.txt'))
        self.assertEqual([path.read_text() for path in archived], ['Retain this work'])
        with closing(sqlite3.connect(self.paths.database)) as connection:
            coordinator = connection.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()[0]
            summary = connection.execute("SELECT summary FROM inbox_events WHERE event_type='workers_retired'").fetchone()[0]
        copies = list((self.paths.agent_workspace(coordinator) / 'work').glob('permanent-workers-*-HANDOVER.md'))
        self.assertEqual(len(copies), 1)
        self.addCleanup(copies[0].unlink, missing_ok=True)
        self.assertIn(str(copies[0]), summary)
        self.assertIn('former-worker', copies[0].read_text())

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
        paths = carry._backup(self.root, wanted['backup'])
        record = {'phase': 'carrying', 'carry': {'backup': carry.BACKUP, 'paths': [str(path) for path in paths]}}
        before = instance_files(self.paths.instance_root)
        status, lines = self.cli('apply')
        self.assertEqual(status, 0, lines)
        self.assertEqual([item['step'] for item in lines[:-1]], ['database', 'instructions', 'agents', 'verify'])
        self.assertTrue(lines[-1]['ok'])
        self.assertIn(b'Updated guidance for this test.', (self.paths.agentic_root / MANAGED).read_bytes())
        open_installation(self.paths, ())
        status, lines = self.cli('plan')
        self.assertEqual((status, lines[-1]['result']), (0, {'needed': False, 'backup': list(module.BACKUP_PATHS)}))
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



class ExtensionSettingTests(CarryFixture):
    """The agents step of the packaged app knows the tools of the extensions, as the service does."""

    def setUp(self):
        super().setUp()
        # The extensions' code is the export's; another test file may have imported this checkout's.
        path, names = list(sys.path), {name for name in sys.modules if name.split('.')[0] == 'qorqut_whatsapp'}
        kept = {name: sys.modules.pop(name) for name in names}

        def back():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split('.')[0] == 'qorqut_whatsapp']:
                del sys.modules[name]
            sys.modules.update(kept)
        self.addCleanup(back)
        extensions = (REPOSITORY / 'qorqut-code/extensions').resolve()
        sys.path[:] = [entry for entry in path if extensions not in Path(entry).resolve().parents]

    def profile(self, role='ordubashy'):
        with closing(sqlite3.connect(self.paths.database)) as connection:
            return next(profile for value, in connection.execute("SELECT profile_json FROM agent_profiles WHERE status='active'")
                        if (profile := json.loads(value))['role']['id'] == role)

    def store(self, profile):
        with closing(sqlite3.connect(self.paths.database)) as connection, connection:
            connection.create_function('inbox_actor', 0, lambda: None)   # the triggers of the store call it
            connection.execute("UPDATE agent_profiles SET profile_json=? WHERE json_extract(profile_json, '$.role.id')=?",
                               (json.dumps(profile), profile['role']['id']))

    def adopt(self):
        owner = InstanceOwnership(self.paths).acquire()
        try:
            return module._adopt(self.paths, self.old / 'src', module._selection(self.paths), owner)
        finally:
            owner.release()

    def without_code(self):
        """The agents step when no extension's code is loaded: nobody knows the extensions' tools."""
        from qorqut.service import runtime as service
        build = service.build_runtime
        return mock.patch.object(service, 'build_runtime',
                                 lambda *args, **options: build(*args, **{**options, 'extension_code': False}))

    def make_tables(self):
        from qorqut.service import runtime as service
        # The tables of the extensions are in the store, as the service's start makes them.
        runtime = service.build_runtime(self.old / 'src', paths=self.paths, make_tables=True)
        self.assertTrue(runtime.registry.known('whatsapp_send'))
        runtime.domains.shared_context.close()
        runtime.database.close()

    def test_a_setting_for_a_tool_of_an_extension_passes_the_agents_step(self):
        self.make_tables()
        # Ordubashy with the owner's setting for a tool of an extension.
        profile = self.profile()
        profile['tool_policy'].setdefault('overrides', {})['whatsapp_send'] = 'signoff'
        self.store(profile)
        # Without the code Ordubashy cannot be started: the step stops, also when there is nothing to change in his profile.
        stopped = r'The update was stopped, because Ordubashy cannot be started with this release: .*whatsapp_send.*\.$'
        with self.without_code(), self.assertRaisesRegex(module.Refused, stopped):
            self.adopt()
        self.assertEqual(self.profile(), profile)
        self.assertEqual(self.adopt()['profiles'], [])
        after = self.profile()
        self.assertEqual(after['tool_policy'], profile['tool_policy'])
        # The whole update ends with the same sentence, and the updater shows it to the owner.
        log = io.StringIO()
        with self.without_code(), redirect_stderr(log):
            status, lines = self.cli('apply')
        self.assertEqual((status, [line.get('step') for line in lines[:-1]]), (1, ['database', 'instructions', 'agents']), lines)
        self.assertRegex(self.carry._message(lines[-1]), '^' + stopped)
        self.assertIn('whatsapp_send', log.getvalue())
        self.assertEqual(self.profile(), after)

    def test_the_same_setting_of_another_agent_is_named_and_the_step_goes_on(self):
        self.make_tables()
        profile, helper = self.profile(), self.profile('learning-applier')
        helper['tool_policy'].setdefault('overrides', {})['whatsapp_send'] = 'signoff'
        self.store(profile)
        self.store(helper)
        with self.without_code():
            done = self.adopt()
        named, = done['named']
        self.assertRegex(named, r'^The agent learning-applier cannot be started with this release: .*whatsapp_send.*\. '
                                r'The update went on\.$')
        self.assertEqual(done['profiles'], [])
        self.assertEqual(self.profile('learning-applier'), helper)

    def test_the_log_of_the_update_names_what_stayed_of_an_owners_role(self):
        from test_role_adoption import GONE, owner_publishes
        owner_publishes(self.paths, self.old / 'src', 'ordubashy', '2.0.0', rules={'tasks_comment': 'deny'}, gone_skill=True)
        log = io.StringIO()
        with redirect_stderr(log):
            self.adopt()
        self.assertEqual(self.profile()['role']['version'], '2.0.1')
        self.assertIn('agent ordubashy: kept: tools tasks_comment\n', log.getvalue())
        self.assertIn(f"agent ordubashy: could not be kept: skills {GONE['id']}\n", log.getvalue())


if __name__ == '__main__':
    unittest.main()
