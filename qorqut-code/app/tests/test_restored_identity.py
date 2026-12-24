"""The copy receipt of a restored installation (``copy_identity.authorize_restored``).

One real installation with a real managed instruction update. A "restore" moves the installation aside, so the original
folders are gone from its path, and copies a kept state to the same path: every folder is new and there is no receipt.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_restored_identity.py
"""
import contextlib
import itertools
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from qorqut import file_identity
from qorqut.agentic import copy_identity, managed_journal, managed_update
from qorqut.agentic.installation import RECORD, open_installation
from qorqut.agentic.provisioning import apply as provision
from qorqut.agentic.support import canonical
from qorqut.agentic.upgrade import apply_upgrade, history_directory, prepare_upgrade, public_plan
from qorqut.service.ownership import InstanceOwnership
from qorqut.source_snapshot import component_digest

REPOSITORY = Path(__file__).resolve().parents[3]
MANAGED = 'qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/agentic-management/bootstrap.md'
ATTRIBUTION = {'actor_kind': 'human', 'actor_id': 'synthetic-owner', 'reason': 'Synthetic update'}
CHANGED = 'Managed instance directory identity changed'
FOREIGN = 'A copy receipt that this restore did not write is already there'
UNFINISHED = 'An unfinished update must be finished before the copy receipt can be written'
DISAGREE = 'A retained update journal does not agree with its intent'
NOT_OPEN = 'The installation does not open with its copy receipt: '

# One process for each open, and one that dies after the receipt is written and before it is checked.
OPEN = '''
import sys
from pathlib import Path
from instance_template import _paths
from qorqut.agentic.installation import open_installation
open_installation(_paths(Path(sys.argv[1]), Path(sys.argv[2])), ())
'''
STOPPED = '''
import os, sys
from pathlib import Path
from instance_template import _paths
from qorqut.agentic import copy_identity, installation
paths = _paths(Path(sys.argv[1]), Path(sys.argv[2]))
real = installation._validated_installed_binding
def check(where, **options):
    if (where.instance_root / 'config' / copy_identity.RECEIPT).exists():
        os._exit(77)
    return real(where, **options)
installation._validated_installed_binding = check
copy_identity.authorize_restored(paths)
'''


def longer_bootstrap(export, line):
    """A release with one more line of managed guidance."""
    target = export / MANAGED
    target.write_bytes(target.read_bytes() + line)
    path = export / 'SOURCE-MANIFEST.json'
    manifest = json.loads(path.read_text())
    for component in manifest['components']:
        component['snapshot_sha256'] = component_digest(export, component, manifest['components'])
    path.write_text(json.dumps(manifest, indent=2) + '\n')


def update(paths, export):
    """The documented offline instruction update."""
    owner = InstanceOwnership(paths).acquire()
    try:
        plan = prepare_upgrade(paths, export)
        if not plan['complete'] or plan['conflicts'] or not plan['changes']:
            raise AssertionError('Could not prepare the managed update: ' + str(plan['conflicts']))
        apply_upgrade(paths, public_plan(plan), attribution=ATTRIBUTION)
    finally:
        owner.release()


class RestoredIdentity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory(prefix='restored-')
        cls.addClassCleanup(folder.cleanup)
        cls.base = Path(folder.name).resolve()
        commit = subprocess.run(['git', '-C', str(REPOSITORY), 'rev-parse', 'HEAD'],
                                check=True, capture_output=True, text=True).stdout.strip()
        from instance_template import export_copy, seeded_instance
        cls.export = export_copy(REPOSITORY, commit, cls.base / 'first')
        cls.releases = []
        for number, name in enumerate(('second', 'third')):
            release = cls.base / name
            shutil.copytree(cls.releases[-1] if number else cls.export, release, symlinks=True)
            longer_bootstrap(release, f'\nSynthetic guidance {number}.\n'.encode())
            cls.releases.append(release)
        cls.home = cls.base / 'instance'
        cls.paths, _ = seeded_instance(cls.home, cls.export, repository=REPOSITORY, commit=commit,
                                       source_export=cls.export)
        (cls.home / 'config/extensions.json').write_text('{"extensions": []}\n')
        os.chmod(cls.home / 'config/extensions.json', 0o600)
        provision(cls.paths)
        cls.turn = itertools.count()
        cls.fresh = cls.keep()
        update(cls.paths, cls.releases[0])
        cls.updated = cls.keep()

    @classmethod
    def keep(cls):
        """A kept state of the installation. Nothing opens it; it is only copied."""
        kept = cls.base / f'kept-{next(cls.turn)}'
        shutil.copytree(cls.home, kept, symlinks=True)
        return kept

    @classmethod
    def move_away(cls):
        """Take the installation from its path. Its folders stay, so no later copy gets their file numbers."""
        aside = cls.base / f'aside-{next(cls.turn)}'
        cls.home.rename(aside)
        return aside

    def restore(self, kept=None):
        """New folders at the original path with the kept content and, as a backup has it, no receipt."""
        kept = kept or self.updated
        self.move_away()
        shutil.copytree(kept, self.home, symlinks=True)
        self.receipt.unlink(missing_ok=True)

    @property
    def receipt(self):
        return self.home / 'config' / copy_identity.RECEIPT

    def call(self):
        owner = InstanceOwnership(self.paths).acquire()
        try:
            return copy_identity.authorize_restored(self.paths)['authorized_completed_updates']
        finally:
            owner.release()

    def process(self, code):
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join(path for path in sys.path if path)}
        return subprocess.run([sys.executable, '-B', '-c', code, str(self.home), str(self.export)], env=env,
                              capture_output=True, text=True, timeout=600, check=False)

    def assertOpens(self):
        open_installation(self.paths, ())
        done = self.process(OPEN)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])

    def assertRefused(self, message):
        with self.assertRaises(Exception) as raised:
            open_installation(self.paths, ())
        self.assertIn(message, str(raised.exception))

    def assertCallRefuses(self, message):
        before = self.receipt.read_bytes() if self.receipt.exists() else None
        with self.assertRaises(ValueError) as raised:
            self.call()
        self.assertTrue(str(raised.exception).startswith(message), str(raised.exception))
        self.assertEqual(self.receipt.read_bytes() if self.receipt.exists() else None, before)

    def journal(self):
        pair, = managed_journal.discover(self.paths).values()
        return pair

    def edit_receipt(self, change):
        receipt = json.loads(self.receipt.read_bytes())
        change(receipt)
        self.receipt.write_bytes(canonical(receipt) + b'\n')

    def restart(self):
        """Changed device numbers in the receipt stand for a restart; a real one cannot be made here."""
        def renumber(receipt):
            sources = [receipt['source']] if 'source' in receipt else [n['source'] for n in receipt['nodes'].values()]
            for identity in [i for folders in (receipt['destination'], *sources) for i in folders.values()]:
                identity['device'] += 1
        self.edit_receipt(renumber)

    def version_2(self):
        """A restore, an update on it and a second restore with its receipt."""
        self.restore()
        self.call()
        update(self.paths, self.releases[1])
        self.restore(self.keep())
        self.assertEqual(self.call(), 2)
        self.assertEqual(json.loads(self.receipt.read_bytes())['version'], 2)

    # ---- the damage cases, each on a restored installation

    def change_journal(self):
        path = self.journal()['journal']
        value = managed_journal.read(path)
        value['intent_sha256'] = '0' * 64
        managed_journal.write(path, value)  # a well-formed journal of another intent

    def change_intent(self):
        path = self.journal()['intent']
        path.write_bytes(path.read_bytes() + b'\n')

    def change_binding(self):
        path = self.home / 'config' / RECORD
        path.write_bytes(path.read_bytes() + b'\n')

    def rewrite_binding(self, **values):
        path = self.home / 'config' / RECORD
        record = json.loads(path.read_bytes())
        record.update(values)
        path.write_text(json.dumps(record))

    def change_instance(self):
        with contextlib.closing(sqlite3.connect(self.paths.agentic_runtime / 'state.sqlite3')) as connection:
            with connection:
                for name, in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                    connection.execute(f'DROP TRIGGER "{name}"')
                connection.execute("UPDATE meta SET value=? WHERE key='instance_id'", ('inst_' + '0' * 32,))

    def cut_history(self):
        subprocess.run(['git', '-C', str(self.paths.agentic_root), 'reset', '-q', '--hard', 'HEAD~1'], check=True)

    # ---- tests

    def test_restored_installation_opens_after_the_one_call(self):
        self.restore()
        self.assertRefused(CHANGED)
        self.assertEqual(self.call(), 1)
        self.assertOpens()
        written = self.receipt.read_bytes()
        receipt = json.loads(written)
        # The exact version 1 shape that earlier releases read: one source for all updates.
        self.assertEqual(set(receipt), {'version', 'instance_id', 'canonical_root', 'source', 'destination', 'nodes'})
        self.assertEqual(receipt['version'], 1)
        self.assertEqual(set(receipt['source']), {'root', 'state', 'git'})
        self.assertEqual([len(value) for value in receipt['nodes'].values()], [64])
        self.assertEqual(self.call(), 1)
        self.assertEqual(self.receipt.read_bytes(), written)

    def test_no_receipt_where_none_is_needed(self):
        self.restore(self.fresh)  # never updated: new folders open without one
        self.assertEqual(self.call(), 0)
        self.assertFalse(self.receipt.exists())
        self.assertOpens()
        self.restore()
        self.assertEqual(self.call(), 1)
        # An original that never moved: its update names the folders that are there.
        self.restore(self.fresh)
        update(self.paths, self.releases[0])
        self.assertEqual(self.call(), 0)
        self.assertFalse(self.receipt.exists())
        self.assertOpens()

    def test_a_further_copy_is_refused(self):
        self.restore()
        self.call()
        restored = self.move_away()
        shutil.copytree(restored, self.home, symlinks=True)
        self.assertRefused(CHANGED)
        self.assertCallRefuses(FOREIGN)

    def test_receipt_of_one_restore_does_not_open_another(self):
        self.restore()
        self.call()
        first = self.receipt.read_bytes()
        self.restore()
        self.receipt.write_bytes(first)
        os.chmod(self.receipt, 0o600)
        self.assertRefused(CHANGED)
        self.assertCallRefuses(FOREIGN)
        self.receipt.unlink()
        self.assertEqual(self.call(), 1)
        self.assertOpens()

    def test_second_restore_without_an_update_between(self):
        self.restore()
        self.call()
        self.restore(self.keep())
        self.assertRefused(CHANGED)
        self.assertEqual(self.call(), 1)
        self.assertEqual(json.loads(self.receipt.read_bytes())['version'], 1)
        self.assertOpens()

    def test_update_on_a_restored_installation_and_a_second_restore(self):
        self.restore()
        self.call()
        first = self.receipt.read_bytes()
        update(self.paths, self.releases[1])
        self.assertOpens()  # no call: the new update names these folders
        self.assertCallRefuses(FOREIGN)
        self.assertEqual(self.receipt.read_bytes(), first)
        self.assertOpens()
        self.restore(self.keep())
        self.assertRefused(CHANGED)
        self.assertEqual(self.call(), 2)
        receipt = json.loads(self.receipt.read_bytes())
        self.assertEqual(receipt['version'], 2)
        self.assertEqual(set(receipt), {'version', 'instance_id', 'canonical_root', 'destination', 'nodes'})
        sources = [node['source'] for node in receipt['nodes'].values()]
        self.assertNotEqual(sources[0], sources[1])
        self.assertOpens()
        self.assertEqual(self.call(), 2)

    def test_a_receipt_opens_after_a_restart(self):
        for version, prepare in ((1, lambda: (self.restore(), self.call())), (2, self.version_2)):
            with self.subTest(version=version):
                prepare()
                self.restart()
                written = self.receipt.read_bytes()
                self.assertOpens()
                self.assertEqual(self.call(), version)  # one update in version 1, two in version 2
                self.assertEqual(self.receipt.read_bytes(), written)

    def test_a_receipt_of_authorize_copy_opens_after_a_restart(self):
        # ``authorize_copy`` has not changed, so this is the receipt that earlier releases wrote.
        self.restore(self.fresh)
        update(self.paths, self.releases[0])
        copy = self.base / 'copied'
        shutil.copytree(self.home, copy, symlinks=True)
        copy_identity.authorize_copy(self.paths, copy)
        self.move_away()
        copy.rename(self.home)
        self.assertEqual(json.loads(self.receipt.read_bytes())['version'], 1)
        self.assertOpens()
        self.restart()
        self.assertOpens()

    def test_a_restart_between_plan_and_apply(self):
        self.restore(self.fresh)
        update(self.paths, self.releases[0])
        path = self.journal()['journal']
        value = managed_journal.read(path)
        for name in ('root', 'gitdir'):  # the journal holds other device numbers than the intent
            value[name]['device'] += 1
        managed_journal.write(path, value)
        self.assertOpens()  # the product itself accepts this without a receipt
        self.restore(self.keep())
        self.assertRefused(CHANGED)
        self.assertEqual(self.call(), 1)
        self.assertOpens()

    def test_other_folders_than_the_receipt_names_are_refused(self):
        def another_file(receipt):
            receipt['destination']['root']['inode'] += 1
        with self.subTest('another file number'):
            self.restore()
            self.call()
            self.edit_receipt(another_file)
            self.assertRefused(CHANGED)
            self.assertCallRefuses(FOREIGN)
        with self.subTest('another mode'):
            self.restore()
            self.call()
            os.chmod(self.paths.agentic_root, 0o750)
            self.assertRefused(CHANGED)
            self.assertCallRefuses(FOREIGN)
        with self.subTest('another volume than the parent'):
            self.restore()
            self.call()
            # Stand-in: a mount cannot be made here, so the receipt check alone is told another parent volume.
            elsewhere = types.SimpleNamespace(matches=file_identity.matches, records_match=file_identity.records_match,
                                              parent_volume=lambda path: file_identity.parent_volume(path) + 1)
            with mock.patch.object(copy_identity, 'file_identity', elsewhere):
                self.assertRefused(CHANGED)

    def test_changed_evidence_is_refused_in_spite_of_the_receipt(self):
        for damage, message in ((self.change_journal, 'Managed completion evidence differs'),
                                (self.change_intent, 'Noncanonical managed intent'),
                                (self.change_binding, 'Managed candidate bytes differ'),
                                (self.change_instance, 'Managed runtime identity differs'),
                                (self.cut_history, 'not in current Git ancestry')):
            with self.subTest(damage.__name__):
                self.restore()
                self.call()
                damage()
                self.assertRefused(message)

    def test_the_call_refuses_and_writes_nothing(self):
        cases = ((self.change_journal, DISAGREE),
                 (self.change_intent, DISAGREE),
                 (lambda: self.rewrite_binding(root=str(self.base / 'elsewhere')),
                  'The binding belongs to another installation path'),
                 (self.change_instance, 'The binding belongs to another instance'),
                 (lambda: self.rewrite_binding(instance_id='inst_' + '0' * 32),
                  'The binding belongs to another instance'),
                 (self.change_binding, NOT_OPEN),
                 (self.cut_history, NOT_OPEN))
        for number, (damage, message) in enumerate(cases):
            with self.subTest(case=number):
                self.restore()
                damage()
                self.assertCallRefuses(message)
                self.assertFalse(self.receipt.exists())

    def test_an_unfinished_update_is_refused(self):
        self.restore()
        self.call()

        def stop(reached, /, **_):
            if reached == 'ref_published':
                raise KeyboardInterrupt
        managed_update._fault_hook, before = stop, managed_update._fault_hook
        try:
            with self.assertRaises(KeyboardInterrupt):
                update(self.paths, self.releases[1])
        finally:
            managed_update._fault_hook = before
        self.receipt.unlink()
        self.assertCallRefuses(UNFINISHED)
        self.assertFalse(self.receipt.exists())

    def test_a_stopped_call_can_be_made_again(self):
        self.restore()
        pending = self.home / 'config' / ('.' + copy_identity.RECEIPT + '.pending')
        pending.write_bytes(b'{"half')  # a stop while the receipt was written
        os.chmod(pending, 0o600)
        done = self.process(STOPPED)  # a stop after it was written, before the last check
        self.assertEqual(done.returncode, 77, done.stderr[-2000:])
        written = self.receipt.read_bytes()
        self.assertEqual(self.call(), 1)
        self.assertEqual(self.receipt.read_bytes(), written)
        self.assertFalse(pending.exists())
        self.assertOpens()
        # The last check fails on a receipt that an earlier call wrote: it stays.
        self.cut_history()
        self.assertCallRefuses(NOT_OPEN)
        self.assertEqual(self.receipt.read_bytes(), written)


if __name__ == '__main__':
    unittest.main()
