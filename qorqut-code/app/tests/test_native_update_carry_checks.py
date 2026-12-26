"""Offline native update checks against a fresh installation."""
import sqlite3
import unittest

from qorqut.bootstrap import native_update_carry as module
from test_native_update_carry import CarryFixture, MANAGED


class CarryCheckTests(CarryFixture):
    def test_owner_and_release_change_same_file_refuses_without_writes(self):
        self.base_store()
        path = self.paths.agentic_root / MANAGED
        path.write_bytes(path.read_bytes() + b'\nLocal text.\n')
        before = path.read_bytes()
        status, lines = self.cli('plan')
        self.assertEqual(status, 1, lines)
        self.assertEqual(lines[-1]['error']['code'], 'instruction_conflict')
        self.assertIn(MANAGED, lines[-1]['error']['details']['paths'])
        self.assertEqual(lines[-1]['error']['message'],
                         f'These instruction files were changed both by you and in the update: {MANAGED}. '
                         'The update was not installed.')
        self.assertEqual(path.read_bytes(), before)

    def test_unrecognised_database(self):
        with sqlite3.connect(self.paths.database) as connection:
            connection.execute('CREATE TABLE unexpected_test_table (id TEXT)')
        status, lines = self.cli('plan')
        self.assertEqual(status, 1, lines)
        self.assertEqual(lines[-1]['error']['code'], 'database_unrecognised')

    def test_nothing_to_carry(self):
        status, lines = self.cli('plan', self.old)
        self.assertEqual((status, lines[-1]['result']), (0, {'needed': False, 'backup': list(module.BACKUP_PATHS)}))

    def test_nonempty_instruction_wal_is_planned_read_only_and_applied(self):
        database, wal = self.wal()
        files = (database, wal, database.with_name(database.name + '-shm'))
        before = [path.read_bytes() if path.exists() else None for path in files]
        status, lines = self.cli('plan')
        self.assertEqual(status, 0, lines)
        instructions = lines[-1]['result']['instructions']
        self.assertEqual(instructions, {'changes': None, 'commit_first': [], 'scan_first': False,
                                        'checkpoint_state': True})
        self.assertEqual([path.read_bytes() if path.exists() else None for path in files], before)
        status, lines = self.cli('apply')
        self.assertEqual(status, 0, lines)

    def test_conflict_discovered_after_instruction_wal_checkpoint(self):
        path = self.paths.agentic_root / MANAGED
        path.write_bytes(path.read_bytes() + b'\nLocal text.\n')
        self.wal()
        status, lines = self.cli('plan')
        self.assertEqual(status, 0, lines)
        self.assertTrue(lines[-1]['result']['instructions']['checkpoint_state'])
        status, lines = self.cli('apply')
        self.assertEqual(status, 1, lines)
        self.assertEqual(lines[-1]['error']['code'], 'instruction_conflict')
        self.assertIn(MANAGED, lines[-1]['error']['details']['paths'])


if __name__ == '__main__':
    unittest.main()
