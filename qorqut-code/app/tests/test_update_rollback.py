"""An app update that fails after the permanent workers were retired leaves the installation as it was, and can be repeated."""
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from types import SimpleNamespace
import unittest

import no_real_clients  # noqa: F401 - before every product import
from test_native_update_carry import FILES, NO_EXTENSIONS, CarryFixture, instance_files, module, upgrade
from qorqut.migration import retire_permanent_workers as retire
from qorqut.service.ownership import InstanceOwnership

WORKER = '5d0c1f5e-7a55-4c63-9f0e-2b8f6b1d9a01'
STAMP = '2026-12-01T10:00:00Z'
# Stands in for the new runtime's Python: the real program, with a failure at the place that the file ``fault`` names.
PYTHON = '''#!{python} -B
import os, signal, sys
sys.path[:0] = {path!r}
from pathlib import Path
from unittest import mock
from qorqut.bootstrap import native_update_carry as carry
from qorqut.migration import package_adoption, task_plans_removal
fault = Path({fault!r}).read_text()
def fail(*_args, **_kwargs):
    raise RuntimeError('Failure for test: ' + fault)
def die(*_args, **_kwargs):
    os.kill(os.getpid(), signal.SIGKILL)
adopt = package_adoption.adopt
def adopt_and_fail(*args, **kwargs):
    adopt(*args, **kwargs)
    fail()
target, name, replacement = {{
    '': (carry, '_step', carry._step),
    'between the commits': (task_plans_removal.TaskPlansRemoval, 'finish', fail),
    'killed between the commits': (task_plans_removal.TaskPlansRemoval, 'finish', die),
    'after the database step': (carry, '_checkpoint', fail),
    'during adoption': (package_adoption, 'adopt', adopt_and_fail),
}}[fault]
arguments = sys.argv[sys.argv.index('qorqut.bootstrap.native_update_carry') + 1:]
with mock.patch.object(target, name, replacement):
    raise SystemExit(carry.main(arguments))
'''


@unittest.skipIf(os.name == 'nt', 'needs a script in the place of the new version\'s Python')
class UpdateRollbackTests(CarryFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.runtime = cls.root / 'runtime'
        cls.fault = cls.root / 'fault'
        cls.new.rename(cls.runtime)
        python = cls.runtime / 'venv/bin/python'
        python.parent.mkdir(parents=True)
        python.write_text(PYTHON.format(python=sys.executable, path=[entry for entry in sys.path if entry], fault=str(cls.fault)))
        python.chmod(0o755)
        cls.populate()
        shutil.rmtree(cls.root / '.update-staging')
        cls.stage()
        # Everything a failed update could change, so that each test starts from the same installation.
        paths = cls.carry._backup(cls.root, [*module.BACKUP_PATHS, 'operations/agents', 'archive'])
        (cls.root / cls.carry.BACKUP).rename(cls.root / 'pristine')
        cls.baseline = {'phase': 'carrying', 'carry': {'backup': cls.carry.BACKUP, 'paths': [str(path) for path in paths]}}

    @classmethod
    def stage(cls):
        (cls.root / '.update-staging').mkdir(mode=0o700)

    @classmethod
    def populate(cls):
        """A store of before the retirement, with a permanent worker that has a folder, an open Task with a plan and a reminder."""
        cls.folder = cls.paths.agent_workspace(WORKER)
        cls.prefix = cls.folder.relative_to(cls.paths.instance_root).as_posix() + '/'
        (cls.folder / 'work/drafts').mkdir(parents=True)
        (cls.folder / 'work/drafts/report.txt').write_text('Half a report')
        (cls.folder / 'work/private.txt').write_text('Only for the owner')
        (cls.folder / 'work/private.txt').chmod(0o400)
        (cls.folder / 'latest').symlink_to('work/drafts/report.txt')
        owner = InstanceOwnership(cls.paths).acquire()
        try:
            with closing(sqlite3.connect(cls.paths.database, isolation_level=None)) as db:
                upgrade.revert(db, NO_EXTENSIONS, to='intake_ledger', discard_rows=True)
                human, = db.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
                db.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,'agent','Atlas',?,?)",
                           (WORKER, STAMP, STAMP))
                db.execute("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,status,profile_json,created_at,updated_at) "
                           "VALUES(?,?,'atlas',?,'active',?,?,?)", (WORKER, WORKER, str(cls.folder), json.dumps({
                               'role': {'id': 'global-worker'}, 'scope': {'kind': 'ecosystem'}, 'status': 'active'}), STAMP, STAMP))
                db.execute("INSERT INTO tasks(project_id,id,title,status,worker_ids_json,fields_json,created_by,created_at,updated_at) "
                           "VALUES(NULL,'t1','Write the report','open',?,?,?,?,?)",
                           (json.dumps([WORKER]), json.dumps({'$task': {'plan': ['Draft it', 'Check it']}}), human, STAMP, STAMP))
                db.execute("INSERT INTO relationships(id,project_id,from_type,from_id,to_type,to_id,role,created_at,updated_at) "
                           "VALUES('rel1',NULL,'task','t1','agent',?,'assigned_to',?,?)", (WORKER, STAMP, STAMP))
                db.execute("INSERT INTO reminders(id,project_id,creator_id,authority_principal_id,recipient_id,text,state,next_at,"
                           "created_at,updated_at) VALUES('r1',NULL,?,?,?,'Send the report','scheduled','2099-01-01T00:00:00Z',?,?)",
                           (human, human, WORKER, STAMP, STAMP))
                db.execute('INSERT INTO agent_current_work(agent_id,item_json,work_updated_at,work_reviewed_at) VALUES(?,?,?,?)',
                           (WORKER, json.dumps({'type': 'task', 'id': 't1'}), STAMP, STAMP))
            with closing(sqlite3.connect(cls.paths.agentic_runtime / 'state.sqlite3')) as db, db:
                db.execute("INSERT INTO runs(run_id,workflow_ref,workflow_revision,created_at,updated_at,actor,control,selection,snapshot) "
                           "VALUES('run-1','task-plan','1',?,?,?,'active','{}',?)",
                           (STAMP, STAMP, json.dumps({'actor_id': 'task-plans', 'actor_kind': 'host'}), json.dumps({'steps': []})))
        finally:
            owner.release()

    def setUp(self):
        backup = self.root / self.carry.BACKUP
        for path in (self.root / '.update-staging', self.root / '.updates', self.root / '.run'):
            shutil.rmtree(path, ignore_errors=True)
        self.stage()
        (self.root / 'pristine').rename(backup)
        try:
            self.carry.restore(self.root, self.baseline)
        finally:
            backup.rename(self.root / 'pristine')
        self.before = instance_files(self.paths.instance_root)
        self.assertEqual(self.owner_of_the_task(), [WORKER])

    def owner_of_the_task(self):
        with closing(sqlite3.connect(self.paths.database)) as db:
            return json.loads(db.execute("SELECT worker_ids_json FROM tasks WHERE id='t1'").fetchone()[0])

    def update(self, fault=''):
        """The updater's part from the backup to the end of the new version's offline program. Returns the update's record."""
        self.fault.write_text(fault)
        record = {'format': 1, 'phase': 'switched'}
        with (self.paths.runtime / 'instance-lifetime.lock').open('a+b') as lock:
            self.carry.locks.acquire(lock, exclusive=True, wait=False)
            self.carry.backup(self.root, os.environ, record, lambda _record: None, lambda *_step: None)
            try:
                self.carry.run(self.root, os.environ, record, lambda _record: None, lambda *_step: None, lock)
            except ValueError:
                log = (self.root / '.update-staging/carry-apply.log').read_text()
                self.assertTrue(fault, log)
                if not fault.startswith('killed'):
                    self.assertIn('Failure for test: ' + fault, log)
            else:
                self.assertFalse(fault)
        return record

    def assert_as_before(self):
        after = instance_files(self.paths.instance_root)
        self.assertEqual(sorted(path for path in self.before.keys() | after.keys() if self.before.get(path) != after.get(path)), [])

    def fails_and_is_taken_back(self, fault):
        record = self.update(fault)
        self.carry.restore(self.root, record)
        self.assert_as_before()

    def test_failure_between_the_commits_of_the_two_stores(self):
        self.fails_and_is_taken_back('between the commits')

    def test_failure_after_the_database_step(self):
        self.fails_and_is_taken_back('after the database step')

    def test_failure_of_the_final_check_after_the_whole_program_succeeded(self):
        self.fails_and_is_taken_back('')

    def test_failure_during_adoption_and_a_second_try(self):
        self.fails_and_is_taken_back('during adoption')
        shutil.rmtree(self.root / '.update-staging')
        self.stage()
        self.update()
        self.assertNotEqual(self.owner_of_the_task(), [WORKER])

        class Store:
            """What the service start hands to the step that moves the folders."""
            def read(inner):
                return closing(SimpleNamespace(connection=(db := sqlite3.connect(self.paths.database)), close=db.close))
        self.assertEqual(retire.finish_moves_at_start(Store(), self.paths), [])
        self.assertFalse(self.folder.exists())
        archive, = (self.paths.instance_root / 'archive').glob('permanent-workers-*')
        moved = instance_files(archive / 'folders' / WORKER)
        self.assertIn('work/drafts/report.txt', moved)
        self.assertEqual(moved, {path.removeprefix(self.prefix): entry for path, entry in self.before.items() if path.startswith(self.prefix)})

    def test_recovery_command_after_the_updater_and_its_program_were_killed(self):
        record = self.update('killed between the commits')
        spec = importlib.util.spec_from_file_location('updater_for_rollback_test', FILES.with_name('native_update.py'))
        updater = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(updater)
        launcher = SimpleNamespace(read_json=lambda path: json.loads(path.read_text()),
                                   save_json=lambda path, value: path.write_text(json.dumps(value)))
        previous, saved = self.root / '.previous-runtime', self.root / '.update-staging/previous-launcher'
        previous.mkdir()
        (previous / 'PAYLOAD.json').write_text('{"version": "9.9.8"}')
        saved.write_text('the launcher of before')
        (self.root / '.run').mkdir()
        (self.root / '.run/update.json').write_text(json.dumps({
            **record, 'old_payload_sha256': updater._file_sha(previous / 'PAYLOAD.json'), 'old_launcher_sha256': updater._file_sha(saved)}))
        try:
            updater._recover(self.root, launcher, self.carry)
            self.assertEqual(json.loads((self.runtime / 'PAYLOAD.json').read_text())['version'], '9.9.8')
        finally:
            for failed in self.root.glob('.updates/*/update-staging/failed-runtime'):
                shutil.rmtree(self.runtime)
                failed.rename(self.runtime)
        self.assert_as_before()

    def test_what_the_step_adds_to_the_backup_takes_no_space(self):
        self.fault.write_text('')
        wanted = self.carry._plan(self.root, os.environ)['backup']
        added = [path for path in wanted if path not in module.BACKUP_PATHS]
        self.assertTrue(added)
        self.carry._backup(self.root, wanted)
        manifest = json.loads((self.root / self.carry.BACKUP / 'BACKUP.json').read_text())
        kinds = {entry['type'] for entry in manifest['entries'] if any(Path(path).is_relative_to(entry['path']) for path in added)}
        self.assertEqual(kinds, {'absent'})


if __name__ == '__main__':
    unittest.main()
