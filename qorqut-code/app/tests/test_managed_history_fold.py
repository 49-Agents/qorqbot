"""Folding old retained managed updates (qorqut.agentic.managed_fold).

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_managed_history_fold.py

As in test_managed_history_cache.py the per-update proof and the current-state checks are recorders; the retained
files, digests, journals, the fold file and the deletions are real. The full proof that ``fold`` runs first is a
recorder too.
"""
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import types
import unittest
from unittest import mock

from qorqut.agentic import installation, managed_fold, managed_feed, managed_journal, managed_update
from qorqut.agentic import managed_ancestry as ancestry
from qorqut.agentic.layout_intent import _conflict
from qorqut.agentic.support import canonical, digest
from qorqut.agentic.upgrade import history_directory, history_snapshot
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

INSTANCE = 'inst_' + '1' * 32
IDENTITY = {'root': {'device': 1, 'inode': 2}, 'state': {'device': 1, 'inode': 3}}
LAYOUT_PRIOR = b'{"layout":"prior"}\n'


class FakeConnection:
    def __init__(self, meta):
        self.meta = meta

    def execute(self, sql, *args):
        return list(self.meta.items()) if 'FROM meta' in sql else []


class FakeStore:
    meta = {}

    def __init__(self, state):
        self.state_dir = state

    @contextlib.contextmanager
    def reader(self):
        yield FakeConnection(self.meta)


class Chain(unittest.TestCase):
    """An installed binding on top of ``COUNT`` retained managed updates (the first has file changes)."""
    COUNT = 6

    def setUp(self):
        self.base = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.base)
        self.paths = types.SimpleNamespace(instance_root=self.base / 'instance', agentic_root=self.base / 'agentic',
                                           agentic_runtime=self.base / 'runtime' / 'agentic', runtime=self.base / 'runtime')
        private_files.make_private_directory(self.paths.runtime, parents=True)
        for directory in (self.paths.agentic_root, self.paths.agentic_runtime):
            directory.mkdir(parents=True, exist_ok=True)
        private_files.make_private_directory(self.paths.instance_root / 'config', parents=True)
        self.history = history_directory(self.paths)
        private_files.make_private_directory(self.history, parents=True)
        self.common = {'instance_id': INSTANCE, 'root': str(self.paths.agentic_root),
                       'state': str(self.paths.agentic_runtime), 'initial_commit': 'c' * 40, 'selected_extensions': []}
        self.layout_prior = digest(LAYOUT_PRIOR)
        self.write(history_snapshot(self.paths, self.layout_prior), LAYOUT_PRIOR)
        base = {**self.common, 'payload': 'base',
                'layout_upgrade': {'format_version': 1, 'prior_binding_sha256': self.layout_prior}}
        self.records, self.raws, self.digests, self.changes = [base], [canonical(base) + b'\n'], [], {}
        for _ in range(self.COUNT):
            self.add_update()
        FakeStore.meta = {'schema_version': '3', 'root_path': str(self.paths.agentic_root), 'instance_id': INSTANCE,
                          'initialized_at': 'now'}
        self.full = mock.Mock(side_effect=self.full_proof)
        self.based = []
        self.proofs = []
        self.recorders = {}
        for owner, name, value in (
                (ancestry, '_load_node', self.full), (ancestry, 'Store', FakeStore), (managed_fold, 'Store', FakeStore),
                (ancestry, '_verify_layout', mock.Mock()), (managed_fold, '_verify_layout', mock.Mock()),
                (ancestry, '_installed_selection', mock.Mock()),
                (ancestry, '_check_identities', mock.Mock()), (ancestry, '_check_ancestor', mock.Mock()),
                (ancestry, '_validate_completed_record',
                 mock.Mock(side_effect=lambda paths, record, raw, **kw: self.based.append((record, raw)))),
                (ancestry, '_validate_binding', mock.Mock()),
                (managed_feed, 'verify_recorded_event', mock.Mock()),
                (installation, '_validated_installed_binding', self.proof)):
            patcher = mock.patch.object(owner, name, value)
            self.recorders[name] = patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch('qorqut.agentic.layout_runtime._offline_reader', lambda store: FakeStore(None).reader())
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- building ------------------------------------------------------------------------------------------------
    def write(self, path, data):
        path.write_bytes(data)
        private_files.set_private(path, mode=0o600)

    def add_update(self):
        number = len(self.digests) + 1
        pd = format(number, 'x') * 64 if number < 16 else ('f%d' % number).ljust(64, '0')
        prior_raw = self.raws[-1]
        self.write(history_snapshot(self.paths, digest(prior_raw)), prior_raw)
        changes = number % 2 == 1
        metadata = {'format_version': 1, 'plan_digest': pd, 'prior_binding_sha256': digest(prior_raw),
                    'intent_sha256': 'e' * 63 + format(number, 'x'), 'resulting_commit': format(number, 'x') * 40}
        record = {**self.common, 'payload': 'update %d' % number, 'managed_upgrade': metadata}
        self.records.append(record)
        self.raws.append(canonical(record) + b'\n')
        self.digests.append(pd)
        self.changes[pd] = changes
        self.write(self.history / ('managed-intent-' + pd + '.json'), b'{"intent":' + str(number).encode() + b'}\n')
        self.write(self.history / ('managed-journal-' + pd + '.json'), self.journal(metadata, changes))
        self.write(self.paths.instance_root / 'config' / installation.RECORD, self.raws[-1])

    def journal(self, metadata, changes):
        value = {'schema_version': 1, 'phase': 'complete', 'plan_digest': metadata['plan_digest'],
                 'intent_sha256': metadata['intent_sha256'], 'attribution': {},
                 'prior_binding_sha256': metadata['prior_binding_sha256'],
                 'root': {'device': 1, 'inode': 2, 'mode': 0o755}, 'gitdir': {'device': 1, 'inode': 4, 'mode': 0o755},
                 'head_identity': '', 'initial_dirs': {}, 'created_dirs': {},
                 'git': {'commit': metadata['resulting_commit']} if changes else None,
                 'index_publication': {} if changes else None, 'provisioning': {}, 'prior_binding': {},
                 'feed': {'change_id': 'chg_' + metadata['plan_digest'][:32], 'sequence': 1} if changes else None,
                 'candidate_sha256': 'f' * 64, 'result': {}}
        value['receipt_sha256'] = digest(value)
        return canonical(value) + b'\n'

    @contextlib.contextmanager
    def proof(self, paths, *, timeout, offline_read_only=False):
        self.proofs.append({'offline': offline_read_only, 'fold_exists': os.path.lexists(managed_fold.location(paths)),
                            'files': sorted(os.listdir(self.history))})
        yield json.loads(self.raws[-1])

    def full_proof(self, paths, record, evidence, *, offline_read_only=False, _read=None):
        index = self.records.index(record)
        pd = record['managed_upgrade']['plan_digest']
        intent = {'plan': {'plan_digest': pd, 'identity': IDENTITY, 'changes': [{}] if self.changes[pd] else []},
                  'receipt_sha256': record['managed_upgrade']['intent_sha256']}
        journal = managed_journal.read(Path(evidence[pd]['journal']))
        return self.raws[index - 1], intent, journal, self.raws[index]

    # -- using ---------------------------------------------------------------------------------------------------
    def verify(self, offline=False):
        self.based.clear()
        record = json.loads(self.raws[-1])
        return ancestry.verify(self.paths, record, self.raws[-1], layout_intents=[], offline_read_only=offline)

    def fold(self, **kwargs):
        return managed_fold.fold(self.paths, **kwargs)

    def names(self):
        return set(os.listdir(self.history))

    def intent_file(self, number):
        return 'managed-intent-' + self.digests[number - 1] + '.json'

    def journal_file(self, number):
        return 'managed-journal-' + self.digests[number - 1] + '.json'

    def snapshot_file(self, index):
        return digest(self.raws[index]) + '.json'

    def rewrite_fold(self, change, *, receipt=True):
        value = json.loads(managed_fold.location(self.paths).read_bytes())
        change(value)
        if receipt:
            value['receipt_sha256'] = digest({k: v for k, v in value.items() if k != 'receipt_sha256'})
        self.write(managed_fold.location(self.paths), canonical(value) + b'\n')


class FoldTests(Chain):
    def test_fold_keeps_the_newest_updates_and_writes_a_valid_fold(self):
        result = self.fold()
        self.assertEqual((result['folded'], result['nodes']), (4, 4))
        self.assertGreater(result['removed_bytes'], 0)
        fold = managed_fold.load(self.paths)
        self.assertEqual([n['plan_digest'] for n in fold['nodes']], self.digests[:4])
        self.assertEqual(fold['base_sha256'], digest(self.raws[0]))
        self.assertEqual(fold['tip_sha256'], digest(self.raws[4]))
        self.assertEqual([n['changes'] for n in fold['nodes']], [True, False, True, False])
        self.assertEqual(fold['nodes'][0]['feed']['change_id'], 'chg_' + self.digests[0][:32])
        self.assertIsNone(fold['nodes'][1]['feed'])
        self.assertEqual(fold['nodes'][2]['journal_sha256'],
                         digest((self.history / self.journal_file(3)).read_bytes()) if os.path.exists(self.history / self.journal_file(3))
                         else fold['nodes'][2]['journal_sha256'])
        self.assertEqual(managed_fold.folded(self.paths), frozenset(self.digests[:4]))
        self.assertEqual(oct(os.stat(managed_fold.location(self.paths)).st_mode & 0o777), '0o600')

    def test_fold_removes_folded_evidence_and_intermediate_snapshots_only(self):
        self.fold()
        names = self.names()
        for number in (1, 2, 3, 4):
            self.assertNotIn(self.intent_file(number), names)
            self.assertNotIn(self.journal_file(number), names)
        for number in (5, 6):
            self.assertIn(self.intent_file(number), names)
            self.assertIn(self.journal_file(number), names)
        # base, tip (also the prior of the first kept update), the second kept update's prior, the layout snapshot
        self.assertEqual({n for n in names if re.fullmatch(r'[0-9a-f]{64}\.json', n)},
                         {self.snapshot_file(0), self.snapshot_file(4), self.snapshot_file(5),
                          self.layout_prior + '.json'})
        self.assertIn(managed_fold.NAME, names)
        self.assertFalse(any(n.startswith('.ancestry-fold.') for n in names))

    def test_snapshots_referenced_by_layout_intents_survive(self):
        intent = {'prior_binding_sha256': digest(self.raws[2]), 'plan': {'binding': {'record_sha256': digest(self.raws[1])}}}
        with mock.patch('qorqut.agentic.layout_intent.retained_intents', return_value=[intent]):
            self.fold()
        names = self.names()
        self.assertIn(self.snapshot_file(1), names)
        self.assertIn(self.snapshot_file(2), names)
        self.assertNotIn(self.snapshot_file(3), names)

    def test_full_offline_proof_runs_before_anything_is_written(self):
        self.fold()
        self.assertEqual(len(self.proofs), 1)
        self.assertTrue(self.proofs[0]['offline'])
        self.assertFalse(self.proofs[0]['fold_exists'])
        self.assertIn(self.intent_file(1), self.proofs[0]['files'])

    def test_failed_proof_writes_nothing(self):
        before = self.names()
        with mock.patch.object(installation, '_validated_installed_binding', side_effect=_conflict('bad')):
            with self.assertRaises(DomainError):
                self.fold()
        self.assertEqual(self.names(), before)

    def test_keep_argument(self):
        self.assertEqual(self.fold(keep=5)['folded'], 1)
        self.assertEqual(managed_fold.folded(self.paths), frozenset(self.digests[:1]))

    def test_second_fold_appends_nodes_and_moves_the_tip(self):
        self.fold()
        old_tip = digest(self.raws[4])
        self.add_update()
        self.add_update()
        self.assertEqual(self.fold()['folded'], 2)
        fold = managed_fold.load(self.paths)
        self.assertEqual([n['plan_digest'] for n in fold['nodes']], self.digests[:6])
        self.assertEqual(fold['base_sha256'], digest(self.raws[0]))
        self.assertEqual(fold['tip_sha256'], digest(self.raws[6]))
        names = self.names()
        self.assertNotIn(old_tip + '.json', names)
        self.assertIn(self.snapshot_file(0), names)
        self.assertIn(self.snapshot_file(6), names)
        self.assertIn(self.snapshot_file(7), names)
        self.assertEqual(self.verify(offline=True), set(self.digests[6:]))

    def test_interrupted_fold_leaves_a_passing_walk_and_the_next_fold_cleans_up(self):
        real = managed_fold._cleanup
        with mock.patch.object(managed_fold, '_cleanup', side_effect=OSError('stopped')):
            with self.assertRaises(OSError):
                self.fold()
        self.assertIn(self.intent_file(1), self.names())
        self.assertIn(managed_fold.NAME, self.names())
        self.assertEqual(self.verify(offline=True), set(self.digests[4:]))
        self.assertEqual(self.fold()['folded'], 0)
        self.assertNotIn(self.intent_file(1), self.names())
        self.assertNotIn(self.snapshot_file(2), self.names())
        self.assertEqual(self.verify(offline=True), set(self.digests[4:]))

    def test_partly_deleted_leftovers_are_tolerated(self):
        with mock.patch.object(managed_fold, '_cleanup', side_effect=OSError('stopped')):
            with self.assertRaises(OSError):
                self.fold()
        (self.history / self.journal_file(2)).unlink()
        (self.history / self.intent_file(3)).unlink()
        self.assertEqual(self.verify(), set(self.digests[4:]))
        self.fold()
        self.assertNotIn(self.intent_file(2), self.names())

    def test_stale_temporary_files_of_an_earlier_fold_are_swept(self):
        stale = self.history / '.ancestry-fold.abc.tmp'
        self.write(stale, b'x')
        self.fold()
        self.assertFalse(stale.exists())

    def test_discover_drops_folded_digests(self):
        self.assertEqual(set(managed_journal.discover(self.paths)), set(self.digests))
        self.fold()
        self.assertEqual(set(managed_journal.discover(self.paths)), set(self.digests[4:]))
        # Leftovers of a folded update stay invisible too.
        self.write(self.history / self.intent_file(1), b'{}\n')
        self.assertEqual(set(managed_journal.discover(self.paths)), set(self.digests[4:]))


class ShortChainTests(Chain):
    COUNT = managed_fold.KEEP

    def test_no_fold_file_when_there_are_not_more_than_keep_updates(self):
        before = self.names()
        self.assertEqual(self.fold(), {'folded': 0})
        self.assertEqual(self.names(), before)
        self.assertIsNone(managed_fold.load(self.paths))
        self.assertEqual(self.verify(offline=True), set(self.digests))


class NoHistoryTests(Chain):
    COUNT = 0

    def test_an_installation_that_never_updated_has_nothing_to_fold(self):
        shutil.rmtree(self.history)
        self.assertEqual(self.fold(), {'folded': 0})
        self.assertFalse(self.history.exists())

    def test_a_history_that_is_not_a_private_directory_is_still_refused(self):
        shutil.rmtree(self.history)
        self.history.write_text('not a directory')
        with self.assertRaises(DomainError):
            self.fold()


class WalkTests(Chain):
    def folded_walk(self, offline):
        self.fold()
        for recorder in ('_check_ancestor', 'verify_recorded_event', '_check_identities'):
            self.recorders[recorder].reset_mock()
        self.full.reset_mock()
        return self.verify(offline=offline)

    def test_walk_passes_offline_and_stops_at_the_tip(self):
        self.assertEqual(self.folded_walk(True), set(self.digests[4:]))
        self.assertEqual(self.full.call_count, 2)
        self.assertEqual([c.args[1]['managed_upgrade']['plan_digest'] for c in self.full.call_args_list],
                         [self.digests[5], self.digests[4]])
        record, raw = self.based[-1]
        self.assertEqual(record, self.records[0])
        self.assertEqual(raw, self.raws[0])

    def test_walk_passes_with_remembered_proofs(self):
        self.assertEqual(self.folded_walk(False), set(self.digests[4:]))
        self.full.reset_mock()
        self.assertEqual(self.verify(), set(self.digests[4:]))
        self.full.assert_not_called()
        self.assertEqual(self.based[-1][1], self.raws[0])

    def test_every_folded_commit_and_feed_event_is_still_checked(self):
        self.folded_walk(True)
        commits = [c.args[1] for c in self.recorders['_check_ancestor'].call_args_list]
        self.assertEqual(sorted(commits), sorted(format(n, 'x') * 40 for n in range(1, 5)))
        events = [c.args[1]['change_id'] for c in self.recorders['verify_recorded_event'].call_args_list]
        self.assertEqual(sorted(events), sorted('chg_' + self.digests[n][:32] for n in (0, 2)))
        # Directory identities (inside the per-update proof) are never asked for a folded update.
        self.recorders['_check_identities'].assert_not_called()

    def test_failed_current_state_check_of_a_folded_update_is_refused(self):
        self.fold()
        self.recorders['verify_recorded_event'].side_effect = _conflict('Managed feed event differs from fixed evidence')
        with self.assertRaises(DomainError):
            self.verify(offline=True)
        self.recorders['verify_recorded_event'].side_effect = None
        self.recorders['_check_ancestor'].side_effect = _conflict('not in ancestry')
        with self.assertRaises(DomainError):
            self.verify(offline=True)

    def test_cumulative_bytes_no_longer_grow_with_folded_updates(self):
        sizes = [p.stat().st_size for p in self.history.iterdir()]
        limit = sum(sizes) - 1
        with mock.patch.object(ancestry, 'MAX_INTENT_BYTES', limit):
            with self.assertRaisesRegex(DomainError, 'cumulative evidence bound'):
                self.verify(offline=True)
            self.fold()
            self.assertEqual(self.verify(offline=True), set(self.digests[4:]))

    def test_fold_bytes_count_against_the_bound(self):
        self.fold()
        with mock.patch.object(ancestry, 'MAX_INTENT_BYTES', 10):
            with self.assertRaises(DomainError):
                self.verify(offline=True)

    def test_chain_can_grow_after_folding_and_fold_again(self):
        self.fold()
        self.add_update()
        self.assertEqual(self.verify(offline=True), set(self.digests[4:]))


class RefusalTests(Chain):
    def setUp(self):
        super().setUp()
        self.fold()

    def refused(self, change=None, *, receipt=True, message=None):
        if change is not None:
            self.rewrite_fold(change, receipt=receipt)
        with self.assertRaisesRegex(DomainError, message or '.'):
            self.verify(offline=True)

    def test_changed_byte(self):
        self.refused(lambda v: v['nodes'][0].update(changes=False, feed=None), receipt=False, message='Invalid managed ancestry fold')

    def test_noncanonical_bytes(self):
        path = managed_fold.location(self.paths)
        self.write(path, json.dumps(json.loads(path.read_bytes()), indent=1).encode() + b'\n')
        with self.assertRaisesRegex(DomainError, 'Invalid managed ancestry fold'):
            self.verify(offline=True)

    def test_unparsable_and_unknown_shape(self):
        path = managed_fold.location(self.paths)
        for data in (b'not json', b'[]\n', b'{}\n'):
            self.write(path, data)
            with self.assertRaisesRegex(DomainError, 'Invalid managed ancestry fold'):
                self.verify(offline=True)

    def test_extra_key_and_wrong_version(self):
        self.refused(lambda v: v.update(extra=1), message='Invalid managed ancestry fold')
        self.rewrite_fold(lambda v: v.update(schema_version=True))
        with self.assertRaisesRegex(DomainError, 'Invalid managed ancestry fold'):
            self.verify(offline=True)

    def test_broken_linkage(self):
        self.refused(lambda v: v['nodes'][1].update(prior_binding_sha256='0' * 64), message='Invalid managed ancestry fold')

    def test_base_that_is_not_the_first_prior(self):
        self.refused(lambda v: v.update(base_sha256='0' * 64), message='Invalid managed ancestry fold')

    def test_tip_that_is_not_the_last_binding(self):
        self.refused(lambda v: v.update(tip_sha256='0' * 64), message='Invalid managed ancestry fold')

    def test_duplicate_plan_digest(self):
        self.refused(lambda v: v['nodes'][1].update(plan_digest=v['nodes'][0]['plan_digest']),
                     message='Invalid managed ancestry fold')

    def test_changes_and_feed_must_agree(self):
        self.refused(lambda v: v['nodes'][0].update(feed=None), message='Invalid managed ancestry fold')

    def test_binding_only_node_with_a_feed(self):
        self.refused(lambda v: v['nodes'][1].update(feed={'change_id': 'x'}), message='Invalid managed ancestry fold')

    def test_empty_nodes_and_bad_hex(self):
        self.refused(lambda v: v.update(nodes=[]), message='Invalid managed ancestry fold')

    def test_bad_commit_hex(self):
        self.refused(lambda v: v['nodes'][0].update(resulting_commit='z' * 40), message='Invalid managed ancestry fold')

    def test_tip_binding_must_name_the_last_node(self):
        def change(value):
            value['nodes'][-1]['resulting_commit'] = '9' * 40
        self.refused(change, message='does not match its tip binding')

    def test_instance_mismatch(self):
        self.refused(lambda v: v['instance'].update(initial_commit='d' * 40), message='another instance')

    def test_base_snapshot_with_a_wrong_digest(self):
        self.write(history_snapshot(self.paths, digest(self.raws[0])), b'{"other":1}\n')
        with self.assertRaisesRegex(DomainError, 'base binding changed'):
            self.verify(offline=True)

    def test_base_snapshot_carrying_managed_upgrade(self):
        # A fold whose base is itself an update: rebuild the fold on top of the first update's binding.
        fold = managed_fold.load(self.paths)
        base_raw = self.raws[1]
        self.write(history_snapshot(self.paths, digest(base_raw)), base_raw)
        def change(value):
            value['base_sha256'] = digest(base_raw)
            value['nodes'][0]['prior_binding_sha256'] = digest(base_raw)
        self.rewrite_fold(change)
        with self.assertRaisesRegex(DomainError, 'not a base binding|base binding'):
            self.verify(offline=True)
        self.assertEqual(fold['base_sha256'], digest(self.raws[0]))

    def test_fold_whose_tip_moved_refuses_even_if_the_walk_goes_on(self):
        self.rewrite_fold(lambda v: (v.update(tip_sha256='0' * 64), v['nodes'][-1].update(binding_sha256='0' * 64)))
        with self.assertRaises(DomainError):
            self.verify(offline=True)

    def test_unfolded_update_that_is_also_folded(self):
        self.rewrite_fold(lambda v: v['nodes'][0].update(plan_digest=self.digests[5]))
        with self.assertRaisesRegex(DomainError, 'Duplicate managed ancestry node'):
            self.verify(offline=True)

    def test_orphan_evidence_of_an_unfolded_update_is_still_refused(self):
        (self.history / self.journal_file(5)).unlink()
        with self.assertRaises(DomainError):
            self.verify(offline=True)

    def test_oversized_fold_file(self):
        path = managed_fold.location(self.paths)
        with mock.patch.object(managed_fold, '_MAX_BYTES', 10):
            with self.assertRaises(Exception):
                managed_fold.load(self.paths)
        self.assertTrue(path.exists())


class UnreachedFoldTests(Chain):
    def foreign_fold(self):
        nodes, previous = [], digest(self.raws[0])
        for number in (1, 2):
            binding = digest(('foreign %d' % number).encode())
            nodes.append({'plan_digest': format(number + 8, 'x') * 64, 'prior_binding_sha256': previous,
                          'binding_sha256': binding, 'intent_sha256': 'e' * 64, 'journal_sha256': 'f' * 64,
                          'resulting_commit': '7' * 40, 'changes': False, 'feed': None})
            previous = binding
        body = {'schema_version': 1, 'kind': 'agentic_managed_fold_v1',
                'instance': {k: self.common[k] for k in ('instance_id', 'root', 'state', 'initial_commit')},
                'base_sha256': digest(self.raws[0]), 'tip_sha256': previous, 'nodes': nodes}
        self.write(managed_fold.location(self.paths), canonical({**body, 'receipt_sha256': digest(body)}) + b'\n')

    def test_walk_refuses_a_fold_whose_tip_is_not_in_the_ancestry(self):
        self.foreign_fold()
        with self.assertRaisesRegex(DomainError, 'fold is not in the binding ancestry'):
            self.verify(offline=True)

    def test_fold_refuses_when_the_existing_fold_is_not_in_the_ancestry(self):
        self.foreign_fold()
        with self.assertRaisesRegex(DomainError, 'not in the binding ancestry'):
            self.fold()


class ApplyTests(unittest.TestCase):
    PD = 'a' * 64
    ATTRIBUTION = {'actor': 'host'}

    class Reached(Exception):
        pass

    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.paths = types.SimpleNamespace(instance_root=self.root / 'instance', agentic_root=self.root / 'agentic',
                                           agentic_runtime=self.root / 'runtime')
        self.history = history_directory(self.paths)
        self.plan = {'plan_digest': self.PD, 'acknowledge_grants': False, 'changes': [{'path': 'a.md'}],
                     'binding': {'record_sha256': 'b' * 64}, 'git': {'head': 'h'},
                     'evidence': {'intent': str(self.history / ('managed-intent-' + self.PD + '.json')),
                                  'journal': str(self.history / ('managed-journal-' + self.PD + '.json'))}}
        self.order = []
        self.patch(managed_update.managed_plan, 'validate_plan')
        self.patch(managed_update.managed_intent, '_retained_plan', return_value=self.plan)
        self.patch(managed_update, 'normalize_attribution', return_value=self.ATTRIBUTION)
        self.patch(managed_update, 'Store')
        self.patch(managed_update.posix_files, 'prepare_publication')
        self.patch(managed_update.managed_fold, 'fold', side_effect=lambda *a, **k: self.order.append('fold'))
        self.patch(managed_update.managed_intent, 'capture', side_effect=lambda *a, **k: self.order.append('capture'))

    def patch(self, owner, name, **kwargs):
        return self.stack.enter_context(mock.patch.object(owner, name, **kwargs))

    def apply(self):
        return managed_update.apply(self.paths, self.plan, attribution=self.ATTRIBUTION)

    def test_fresh_update_folds_before_capture(self):
        self.patch(managed_update.managed_journal, 'discover', return_value={})
        result = self.apply()
        self.assertTrue(result['no_change'])
        self.assertEqual(self.order, ['fold', 'capture'])

    def test_resume_does_not_fold(self):
        self.patch(managed_update.managed_journal, 'discover', return_value={self.PD: {'intent': Path('i')}})
        self.patch(managed_update, 'read_private_file', return_value=b'{}')
        self.patch(managed_update.managed_intent, '_read_retained',
                   return_value={'plan': self.plan, 'attribution': self.ATTRIBUTION})
        self.patch(managed_update, '_check_source_if_present', side_effect=self.Reached)
        with self.assertRaises(self.Reached):
            self.apply()
        self.assertEqual(self.order, [])

    def test_incomplete_other_operation_does_not_fold(self):
        self.patch(managed_update.managed_journal, 'discover', return_value={'c' * 64: {'intent': Path('i')}})
        with self.assertRaisesRegex(DomainError, 'Another managed operation is incomplete'):
            self.apply()
        self.assertEqual(self.order, [])

    def replay(self, prior_chain, fold, installed):
        self.patch(managed_update.managed_journal, 'discover', return_value={self.PD: {'intent': Path('i'), 'journal': Path('j')}})
        self.patch(managed_update.managed_journal, 'read', return_value={'phase': 'complete'})
        self.patch(managed_update, 'read_binding_bytes', return_value=installed)
        reads = []
        def read(path, max_bytes=None):
            reads.append(path)
            return prior_chain[Path(path).name[:-5]]
        self.patch(managed_update, 'read_private_file', side_effect=read)
        self.patch(managed_update.managed_fold, 'load', return_value=fold)
        current = json.loads(installed)
        cm = mock.MagicMock()
        cm.__enter__.return_value = current
        self.patch(installation, '_validated_installed_binding', return_value=cm)
        return reads

    def test_replay_membership_walk_stops_at_the_tip(self):
        other = 'd' * 64
        tip_raw = canonical({'managed_upgrade': {'plan_digest': 'e' * 64, 'prior_binding_sha256': '1' * 64}}) + b'\n'
        # The first prior read is the tip binding; the walk must stop there instead of reading its prior.
        tip = digest(tip_raw)
        installed = canonical({'managed_upgrade': {'plan_digest': other, 'prior_binding_sha256': tip}}) + b'\n'
        reads = self.replay({tip: tip_raw}, {'nodes': [{'plan_digest': 'e' * 64}]}, installed)
        with self.assertRaisesRegex(DomainError, 'does not belong to binding ancestry'):
            self.apply()
        self.assertEqual([Path(p).name for p in reads], [tip + '.json'])

    def test_replay_membership_without_a_fold_reads_further(self):
        other = 'd' * 64
        deeper = canonical({'payload': 'base'}) + b'\n'
        first = canonical({'managed_upgrade': {'plan_digest': 'e' * 64, 'prior_binding_sha256': digest(deeper)}}) + b'\n'
        installed = canonical({'managed_upgrade': {'plan_digest': other, 'prior_binding_sha256': digest(first)}}) + b'\n'
        reads = self.replay({digest(first): first, digest(deeper): deeper}, None, installed)
        with self.assertRaisesRegex(DomainError, 'does not belong to binding ancestry'):
            self.apply()
        self.assertEqual(len(reads), 2)

    def test_replay_of_an_unfolded_member_still_works(self):
        installed = canonical({'managed_upgrade': {'plan_digest': self.PD, 'prior_binding_sha256': '1' * 64}}) + b'\n'
        reads = self.replay({}, {'nodes': [{'plan_digest': '2' * 64}]}, installed)
        self.patch(managed_update.managed_journal, 'read',
                   return_value={'phase': 'complete', 'attribution': {'other': True}})
        with self.assertRaisesRegex(DomainError, 'attribution changed'):
            self.apply()
        self.assertEqual(reads, [])


if __name__ == '__main__':
    unittest.main()
