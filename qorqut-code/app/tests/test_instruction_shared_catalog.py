"""One walk of the instruction tree serves every read until something changes, on a real authoring root."""
import os
import threading
import time
import unittest
from unittest import mock

from qorqut_agentic import AgenticLayer, catalog_api, files
from qorqut_agentic.errors import AgenticError, NotFoundError, StateConflictError

import test_extension_records as records
import test_instruction_snapshot_reuse as fixtures

SKILL, SKILL_PATH = fixtures.SKILL, fixtures.SKILL_PATH


class SharedTests(unittest.TestCase):
    write_skill, apply_skill = fixtures.Fixture.write_skill, fixtures.Fixture.apply_skill
    counted = fixtures.Fixture.counted

    def make_resolver(self):
        """The layer alone is enough here."""

    def setUp(self):
        fixtures.Fixture.setUp(self)
        self.scan()
        self.scan()

    def scan(self):
        return self.layer.changes.scan()

    def body(self, name='SKILL.md', **options):
        return self.layer.catalog.read_resource('demo', 'skills/greeting/' + name, **options)['content']

    def walks(self, *reads):
        with self.counted() as counts:
            for read in reads:
                read()
        return counts['inventories']

    def test_all_kinds_of_reads_share_one_walk(self):
        catalog = self.layer.catalog
        reads = (self.body, catalog.list, catalog.revision, catalog.validate, lambda: catalog.read_entry('demo/greeting'))
        self.assertEqual(self.walks(*reads, *reads), 1)

    def test_a_hand_edit_is_seen_after_a_scan_and_an_applied_change_at_once(self):
        self.body()
        self.write_skill(SKILL + '\nBy hand.\n')
        self.assertEqual(self.body(), SKILL)
        self.scan()
        self.assertTrue(self.body().endswith('By hand.\n'))
        self.apply_skill(SKILL + '\nApplied.\n')
        self.assertTrue(self.body().endswith('Applied.\n'))

    def test_without_a_scan_one_walk_lasts_ten_seconds_and_with_one_as_long_as_nothing_changes(self):
        now = time.monotonic()
        with mock.patch('time.monotonic', side_effect=lambda: now):
            self.body()
            now += 9.9
            self.assertEqual(self.walks(self.body), 0)
            self.scan()
            now += 9.9
            self.assertEqual(self.walks(self.body), 0)
            now += 0.2
            self.write_skill(SKILL + '\nBy hand.\n')
            self.assertEqual(self.walks(self.body), 1)
            self.assertTrue(self.body().endswith('By hand.\n'))

    def test_an_edit_that_no_scan_recorded_is_never_kept(self):
        self.write_skill(SKILL + '\nBy hand.\n')
        self.assertEqual(self.walks(self.body, self.body), 2)
        self.write_skill(SKILL)
        self.assertEqual(self.body(), SKILL)

    def test_reads_of_an_edit_that_no_scan_recorded_do_not_wait_for_each_other(self):
        self.write_skill(SKILL + '\nBy hand.\n')
        self.body()
        together, found = threading.Barrier(2), []

        def walk(tree):
            together.wait(10)       # breaks unless both reads are walking at once
            return files.DiskSource(tree)

        threads = [threading.Thread(target=lambda: found.append(self.body())) for _ in range(2)]
        with mock.patch.object(catalog_api, 'DiskSource', walk):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(found, [SKILL + '\nBy hand.\n'] * 2)

    def test_a_file_that_no_longer_matches_is_read_from_a_fresh_walk(self):
        path = self.tree / SKILL_PATH
        for change, expected in ((lambda: self.write_skill('Changed.\n'), 'Changed.\n'), (path.unlink, NotFoundError)):
            self.write_skill(SKILL)
            self.scan()
            self.layer.catalog.revision()  # walks, and reads no file
            change()
            if isinstance(expected, str):
                self.assertEqual(self.body(), expected)
            else:
                self.assertRaises(expected, self.body)
        # One written since is found too, and a second failure is the caller's.
        self.write_skill(SKILL)
        self.scan()
        self.layer.catalog.revision()
        (path.parent / 'more.md').write_text('More.\n')
        self.assertEqual(self.body('more.md'), 'More.\n')
        (path.parent / 'more.md').unlink()
        self.layer.catalog.revision()
        with mock.patch.object(files.SafeTree, 'read', return_value=b'other'), self.assertRaises(StateConflictError):
            self.layer.catalog.read_entry('demo/greeting')

    def test_the_limits_of_a_read_and_of_what_is_kept(self):
        self.body()
        with self.assertRaises(AgenticError) as caught:
            self.body(max_bytes=1)
        self.assertEqual(caught.exception.code, 'limit_exceeded')
        source = self.layer.catalog._shared.catalog.source
        self.assertEqual(list(source._cache), [SKILL_PATH])
        for name in ('SHARED_FILE_BYTES', 'SHARED_BYTES'):
            source._cache.clear()
            source._kept = 0
            with mock.patch.object(files, name, 10):
                self.assertEqual(self.body(), SKILL)
            self.assertEqual(source._cache, {})

    def test_a_caller_cannot_change_what_the_next_one_gets(self):
        catalog = self.layer.catalog
        reads = (catalog.list, catalog.validate, lambda: catalog.read_entry('demo/greeting'))

        def spoil(value):
            for item in list(value.values()) if isinstance(value, dict) else value:
                if isinstance(item, (dict, list)):
                    spoil(item)
            value.clear()

        for read in reads:
            expected = repr(read())
            spoil(read())
            self.assertEqual(repr(read()), expected)

    def test_a_read_inside_a_change_sees_it_and_keeps_nothing(self):
        self.body()
        with self.layer._ctx.store.lock(exclusive=True):
            self.write_skill('Half done.\n')
            self.assertEqual(self.body(), 'Half done.\n')
            self.write_skill(SKILL)
        self.assertEqual(self.body(), SKILL)

    def test_a_write_after_a_read_leaves_no_write_ahead_log(self):
        # An offline update reads and writes in one process, and refuses a database that still has one.
        other = AgenticLayer.open(self.tree, self.layer._ctx.store.state_dir)
        for layer in (self.layer, other):
            self.assertTrue(layer.catalog.revision())
        self.apply_skill(SKILL + '\nApplied.\n')
        log = self.layer._ctx.store.db_path.with_name(self.layer._ctx.store.db_path.name + '-wal')
        self.assertFalse(log.exists() and log.stat().st_size)

    def test_switched_off_every_read_walks(self):
        with mock.patch.object(catalog_api, 'load_cache_enabled', return_value=False):
            self.assertEqual(self.walks(self.body, self.body), 2)

    def test_concurrent_first_reads_build_once(self):
        barrier, found = threading.Barrier(8), []

        def read():
            barrier.wait(10)
            found.append(self.body())

        threads = [threading.Thread(target=read) for _ in range(8)]
        self.assertEqual(self.walks(*(thread.start for thread in threads), *(thread.join for thread in threads)), 1)
        self.assertEqual(found, [SKILL] * 8)

    @unittest.skipUnless(hasattr(os, 'fork'), 'only where a process can fork')
    def test_a_forked_child_does_not_use_the_parents(self):
        self.body()
        with catalog_api._building:  # as if another thread of the parent were building
            child = os.fork()
            if not child:
                status = 1
                try:
                    status = 0 if self.walks(self.body, self.body) == 1 else 2
                finally:
                    os._exit(status)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 0)


class ManyExtensionsTests(records.ExtensionRecordTypeTests):
    """The reads of installed extensions, each of which asks the layer for files of its own."""

    def test_the_files_and_the_record_types_of_many_extensions_cost_one_walk(self):
        self.place()
        names = [f'extra{number}' for number in range(4)]
        for name in names:
            self.copy(name)
            path = self.downloaded / name / 'plugin' / 'records.yaml'
            path.write_text(path.read_text().replace('id: connection', 'id: ' + name))
        provider = self.provider()
        for name in ('network', *names):
            self.switch(True, ext_id=name)
        invoke = self.tasks(provider)
        self.layer.changes.scan()
        self.layer.changes.scan()
        self.layer.catalog._shared = None
        with mock.patch.object(catalog_api, 'DiskSource', wraps=catalog_api.DiskSource) as walks:
            for _ in range(6):
                for name in ('network', *names):
                    self.assertTrue(self.found.plugin_file(name, 'records.yaml'))
            for _ in range(2):
                self.assertEqual(len(self.ok(invoke('tasks_config_get', {}))['record_types']), 5)
                self.layer.changes.scan()
        self.assertEqual(walks.call_count, 1)


def load_tests(loader, tests, pattern):
    """The extension tests lend only their fixture."""
    suite = loader.loadTestsFromTestCase(SharedTests)
    suite.addTest(ManyExtensionsTests('test_the_files_and_the_record_types_of_many_extensions_cost_one_walk'))
    return suite


if __name__ == '__main__':
    unittest.main()
