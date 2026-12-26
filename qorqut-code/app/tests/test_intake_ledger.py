"""The intake ledger table, its repository and its migration step."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from qorqut.extensions import NO_EXTENSIONS
from qorqut.migration import intake_ledger, upgrade
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.inbox.intake_ledger import IntakeLedger, started_at
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.inventory import read_objects
from qorqut_operations.storage.sqlfunctions import install_sql_functions

NOTE = ('owner_note', 'task-note:42')
PRINCIPAL = ("INSERT INTO principals(id,kind,display_name,created_at,updated_at) "
             "VALUES('owner','human','Owner','now','now')")
START = ('table', 'intake_start')
PREVIOUS = upgrade.STATES[upgrade.STATES.index(intake_ledger.NAME) - 1]


class IntakeLedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name).resolve() / 'operations.sqlite3'  # the temporary folder is behind a symbolic link on macOS
        self.states = upgrade.chain(NO_EXTENSIONS, tables=())

    def database(self):
        database = Database(self.path, assembly=self.states[-1][0])
        database.initialize_target()
        self.addCleanup(database.close)
        with database.transaction() as uow:
            uow.connection.execute(PRINCIPAL)
        return database

    def ensure(self, uow, source=NOTE):
        return IntakeLedger(uow).ensure(source, 'owner', '2026-12-13T10:00:00Z')

    def before_the_step(self):
        """A store at the state before the intake ledger's step, and a raw connection to upgrade it."""
        database = Database(self.path, assembly=self.states[upgrade.STATES.index(intake_ledger.NAME) - 1][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        return connection

    def target_database(self):
        database = Database(self.path, assembly=self.states[-1][0]).open_existing()
        self.addCleanup(database.close)
        return database

    def test_a_row_round_trips_and_a_stale_revision_is_refused(self):
        database = self.database()
        with database.transaction() as uow:
            row = self.ensure(uow)
            self.assertEqual(self.ensure(uow), row)
            self.assertEqual((row['source_kind'], row['source_id'], row['revision'], row['refusals_json'], row['project_id']),
                             (*NOTE, 1, {}, None))
            changes = {'clauses_json': [{'id': 'c1'}], 'dispositions_json': {'c1': 'information'},
                       'completed_at': 'later', 'completed_by': 'owner', 'handled_at': 'later'}
            saved = IntakeLedger(uow).save(row, changes, 1)
            self.assertEqual(saved['revision'], 2)
            self.assertEqual({key: saved[key] for key in changes}, changes)
            self.assertEqual(IntakeLedger(uow).get(NOTE), saved)
            with self.assertRaises(DomainError) as refusal:
                IntakeLedger(uow).save(row, {'handled_at': 'stale'}, 1)
            self.assertEqual(refusal.exception.code, 'revision_conflict')
            self.assertEqual(IntakeLedger(uow).get(NOTE), saved)

    def test_refusals_count_per_item_and_missing_fields(self):
        database = self.database()
        with database.transaction() as uow:
            ledger = IntakeLedger(uow)
            self.ensure(uow)
            self.assertEqual([ledger.record_refusal(NOTE, 'c1:track', ['due', 'task_id']) for _ in range(3)], [1, 2, 3])
            self.assertEqual(ledger.record_refusal(NOTE, 'c2:answer', ['reply_id']), 1)
            self.assertEqual(ledger.record_refusal(NOTE, 'c1:track', ['due']), 1)
            self.assertEqual(ledger.record_refusal(NOTE, 'c1:track', ['due']), 2)
            ledger.clear_refusal(NOTE, 'c1:track')
            self.assertEqual(ledger.record_refusal(NOTE, 'c1:track', ['due']), 1)
            self.assertEqual(ledger.record_refusal(NOTE, 'c2:answer', ['reply_id']), 2)

    def test_the_table_refuses_deletes_identity_changes_and_submission_clauses(self):
        database = self.database()
        with database.transaction() as uow:
            row = self.ensure(uow)
            IntakeLedger(uow).save(row, {'completed_at': 'later', 'completed_by': 'owner'}, 1)
            for statement in ('DELETE FROM intake_ledger',
                              "UPDATE intake_ledger SET source_kind='owner_chat'",
                              "UPDATE intake_ledger SET source_id='chat:1'",
                              "UPDATE intake_ledger SET owner_principal_id='other'",
                              "UPDATE intake_ledger SET input_at='later'",
                              "UPDATE intake_ledger SET completed_at='again'"):
                with self.assertRaises(sqlite3.IntegrityError, msg=statement):
                    uow.connection.execute(statement)
            submission = self.ensure(uow, ('signoff_submission', 'abcdef'))
            for column in ('clauses_json', 'dispositions_json'):
                with self.assertRaises(sqlite3.IntegrityError, msg=column):
                    IntakeLedger(uow).save(submission, {column: []}, 1)
            with self.assertRaises(sqlite3.IntegrityError):
                self.ensure(uow, ('owner_chat', 'chat: 1'))

    def test_migration_adds_the_table_and_backward_keeps_rows(self):
        database = Database(self.path, assembly=self.states[upgrade.STATES.index(intake_ledger.NAME) - 1][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        before = read_objects(connection)
        self.assertNotIn(('table', 'intake_ledger'), before)
        previous = upgrade.STATES[upgrade.STATES.index(intake_ledger.NAME) - 1]
        # Applying runs every step from the ledger's on, in the chain's own order.
        self.assertEqual(upgrade.apply(connection)['added'], list(upgrade.STATES[upgrade.STATES.index(intake_ledger.NAME):]))
        # The steps after the ledger's add their own objects; the ledger's are among what appeared.
        self.assertLessEqual(intake_ledger.OBJECTS, set(read_objects(connection)) - set(before))
        # The read mark table comes in with the same step. It holds no retained content, so a rollback drops it
        # with the step, like the start row.
        self.assertIn(('table', 'inbox_reads'), read_objects(connection))
        connection.execute(PRINCIPAL)
        connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) "
                           "VALUES('agent','agent','Agent','now','now')")
        connection.execute("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,created_at,updated_at) "
                           "VALUES('agent','agent','Agent','/w/agent','{}','now','now')")
        connection.execute("INSERT INTO inbox_reads(agent_id,last_read_at) VALUES('agent','2026-12-13T10:00:00Z')")
        upgrade.revert(connection, to=previous)
        self.assertEqual(read_objects(connection), before)
        upgrade.apply(connection)
        connection.execute("INSERT INTO intake_ledger(source_kind,source_id,owner_principal_id,input_at,created_at,updated_at) "
                           "VALUES('owner_chat','chat:1','owner','now','now','now')")
        for discard_rows in (False, True):
            with self.assertRaises(DomainError):
                upgrade.revert(connection, to=previous, discard_rows=discard_rows)
        self.assertEqual(connection.execute('SELECT count(*) FROM intake_ledger').fetchone()[0], 1)

    def test_upgrading_writes_one_row_with_the_time_of_the_run(self):
        connection = self.before_the_step()
        before = utc_now()
        upgrade.apply(connection)
        after = utc_now()
        rows = connection.execute('SELECT id,started_at FROM intake_start').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], 'service')
        self.assertTrue(before <= rows[0][1] <= after, rows[0][1])
        with self.target_database().read() as uow:
            self.assertEqual(started_at(uow), rows[0][1])

    def test_the_start_row_cannot_be_updated_or_deleted(self):
        connection = self.before_the_step()
        upgrade.apply(connection)
        for statement in ("UPDATE intake_start SET started_at='2026-12-13T09:00:00Z'",
                          'DELETE FROM intake_start'):
            with self.assertRaises(sqlite3.IntegrityError, msg=statement):
                connection.execute(statement)
        self.assertEqual(connection.execute('SELECT count(*) FROM intake_start').fetchone()[0], 1)

    def test_a_new_installation_has_no_row_and_starts_at_its_creation(self):
        database = self.database()
        with database.transaction() as uow:
            uow.connection.execute("INSERT INTO installation(id,installation_id,owner_principal_id,created_at,updated_at) "
                                   "VALUES('service','00000000-0000-4000-8000-000000000000','owner',"
                                   "'2026-12-13T09:00:00.000000Z','2026-12-13T09:00:00.000000Z')")
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM intake_start').fetchone()[0], 0)
            self.assertEqual([row[1] for row in uow.connection.execute('PRAGMA table_info(inbox_reads)')],
                             ['agent_id', 'last_read_at'])
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM inbox_reads').fetchone()[0], 0)
            self.assertEqual(started_at(uow), '2026-12-13T09:00:00.000000Z')

    def test_revert_with_an_empty_ledger_ignores_the_start_row_and_reapply_writes_a_new_time(self):
        connection = self.before_the_step()
        upgrade.apply(connection)
        first = connection.execute('SELECT started_at FROM intake_start').fetchone()[0]
        result = upgrade.revert(connection, to=PREVIOUS)
        self.assertEqual(result['dropped_rows'][intake_ledger.NAME], 0)
        self.assertNotIn(START, read_objects(connection))
        before = utc_now()
        upgrade.apply(connection)
        after = utc_now()
        second = connection.execute('SELECT started_at FROM intake_start').fetchone()[0]
        self.assertTrue(before <= second <= after, second)
        self.assertGreaterEqual(second, first)

    def test_applying_an_already_current_store_keeps_the_time(self):
        connection = self.before_the_step()
        upgrade.apply(connection)
        first = connection.execute('SELECT started_at FROM intake_start').fetchone()[0]
        self.assertEqual(upgrade.apply(connection)['added'], [])
        self.assertEqual(connection.execute('SELECT started_at FROM intake_start').fetchone()[0], first)


if __name__ == '__main__':
    unittest.main()
