"""The removal of the delegation columns (and their foreign keys) of agent_messages and browser_turns: reversible and exact."""
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from qorqut.instance_paths import InstancePaths
from qorqut.extensions import ExtensionSet
from qorqut.migration import delegation_columns, delegation_tables, upgrade
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.inventory import read_objects
from qorqut_operations.storage.sqlfunctions import install_sql_functions

POSITION = upgrade.STATES.index(delegation_columns.NAME)
BEFORE = POSITION - 1
NOW = '2026-12-18T00:00:00Z'
GONE = {'agent_messages': delegation_columns.COLUMNS['agent_messages'], 'browser_turns': delegation_columns.COLUMNS['browser_turns']}


class Case(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.paths = InstancePaths(self.directory / 'instance', {})
        self.states = upgrade.chain(ExtensionSet(()), tables=())

    def store(self, index):
        path = self.directory / 'operations.sqlite3'
        database = Database(path, assembly=self.states[index][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        connection.execute('PRAGMA foreign_keys=ON')
        return connection

    def fill(self, connection, messages=3, turns=3):
        run = connection.execute
        for name in ('agent', 'owner'):
            run("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,?,?,?,?)",
                (name, 'agent' if name == 'agent' else 'human', name, NOW, NOW))
        run("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,status,profile_json,created_at,updated_at) "
            "VALUES('agent','agent','ordubashy','/tmp/o','active','{}',?,?)", (NOW, NOW))
        run("INSERT INTO operational_assignments(id,parent_principal_id,scope_json,objective,plan_json,plan_revision,"
            "allowed_operations_json,resource_bounds_json,selected_model,reasoning_effort,state,max_attempts,created_at,updated_at) "
            "VALUES('a1','agent','{}','Do it','[]',1,'[]','{}','m','low','queued',3,?,?)", (NOW, NOW))
        for number in range(messages):
            event = run("INSERT INTO inbox_events(source_type,source_id,event_type,summary,created_at) VALUES('agent_messages',?,'m','s',?)",
                        (f'm{number}', NOW)).lastrowid
            delegated = number == 0
            run("INSERT INTO agent_messages(id,event_id,sender_id,recipient_id,thread_id,body,created_at,summary,"
                "delegation_assignment_id,delegation_generation,delegation_binding_id,delegation_plan_revision,"
                "current_sender_id,current_recipient_id) VALUES(?,?,'agent','owner',?,?,?,?,?,?,?,?,'agent','owner')",
                (f'm{number}', event, 'm0', f'body {number}', NOW, 'sum', 'a1' if delegated else None, 2 if delegated else None,
                 None, 1 if delegated else None))
        for number in range(turns):
            run("INSERT INTO browser_turns(id,browser_key,assignment_id,parent_principal_id,execution_generation,requester_kind,"
                "requester_id,state,created_at,updated_at) VALUES(?,?,?,'agent',?,?,'x','queued',?,?)",
                (f't{number}', f'k{number}', 'a1' if number == 0 else None, 1 if number == 0 else None,
                 'assignment' if number == 0 else 'agent', NOW, NOW))

    def checksum(self, connection, table):
        columns = [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")') if row[1] not in GONE[table]]
        digest = hashlib.sha256()
        rows = connection.execute(f'SELECT rowid,{",".join(columns)} FROM "{table}" ORDER BY rowid').fetchall()
        for row in rows:
            digest.update(repr(tuple(row)).encode())
        return len(rows), digest.hexdigest()

    def sums(self, connection):
        return {table: self.checksum(connection, table) for table in GONE}

    def assertProtected(self, connection):
        for statement in ("UPDATE agent_messages SET body='changed' WHERE id='m1'", "DELETE FROM agent_messages WHERE id='m1'"):
            with self.assertRaises(sqlite3.DatabaseError) as raised:
                connection.execute(statement)
            self.assertIn('immutable', str(raised.exception))
        self.assertEqual(connection.execute("SELECT body FROM agent_messages WHERE id='m1'").fetchone()[0], 'body 1')


class ChainTests(Case):
    def test_the_transform_runs_before_the_tables_drop(self):
        self.assertLess(upgrade.STATES.index(delegation_columns.NAME), upgrade.STATES.index(delegation_tables.NAME))

    def test_the_states_differ_by_exactly_the_columns_their_keys_and_indexes(self):
        before, after = self.states[BEFORE][1], self.states[POSITION][1]
        for table, columns in GONE.items():
            self.assertNotIn(' REFERENCES operational_', after[('table', table)][1])
            for column in columns:
                self.assertIn(column, before[('table', table)][1])
                self.assertNotIn(column, after[('table', table)][1])
        changed = {key for key in before if after.get(key) != before[key]}
        self.assertEqual(changed, {*delegation_columns.CHANGED, *delegation_columns.REMOVES})
        for key in set(after) - set(delegation_columns.CHANGED):
            self.assertEqual(after[key], before[key])

    def test_the_build_no_longer_names_the_dropped_tables_in_any_definition(self):
        last = self.states[-1][1]
        for key, (_, sql) in last.items():
            for table in delegation_tables.TABLES:
                self.assertNotIn(table, sql, key)


class TransformTests(Case):
    def test_forward_keeps_rows_and_other_columns_and_backward_restores_the_schema_exactly(self):
        connection = self.store(BEFORE)
        self.fill(connection)
        before_sums, before_schema = self.sums(connection), read_objects(connection)
        self.assertEqual(before_sums['agent_messages'][0], 3)
        connection.execute('BEGIN IMMEDIATE')
        delegation_columns.forward(connection, self.states[POSITION][1])
        connection.execute('COMMIT')
        self.assertEqual(read_objects(connection), self.states[POSITION][1])
        self.assertEqual(self.sums(connection), before_sums)
        self.assertProtected(connection)
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        connection.execute('BEGIN IMMEDIATE')
        delegation_columns.backward(connection)
        connection.execute('COMMIT')
        self.assertEqual(read_objects(connection), before_schema)
        self.assertEqual(self.sums(connection), before_sums)
        self.assertEqual(connection.execute('SELECT count(*) FROM agent_messages WHERE delegation_assignment_id IS NOT NULL OR '
                                            'delegation_generation IS NOT NULL OR delegation_plan_revision IS NOT NULL').fetchone()[0], 0)
        self.assertEqual(connection.execute('SELECT count(*) FROM browser_turns WHERE assignment_id IS NOT NULL OR '
                                            'execution_generation IS NOT NULL').fetchone()[0], 0)
        self.assertProtected(connection)
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_an_empty_store_and_a_large_one_both_work(self):
        for count in (0, 1500):
            with self.subTest(rows=count):
                (self.directory / 'operations.sqlite3').unlink(missing_ok=True)
                connection = self.store(BEFORE)
                if count:
                    self.fill(connection, messages=3, turns=3)
                    for number in range(3, count):
                        event = connection.execute("INSERT INTO inbox_events(source_type,source_id,event_type,summary,created_at) "
                                                   "VALUES('agent_messages',?,'m','s',?)", (f'm{number}', NOW)).lastrowid
                        connection.execute("INSERT INTO agent_messages(id,event_id,sender_id,recipient_id,thread_id,body,created_at,"
                                           "delegation_generation,current_sender_id,current_recipient_id) "
                                           "VALUES(?,?,'agent','owner','m0','b',?,5,'agent','owner')", (f'm{number}', event, NOW))
                before = self.sums(connection)
                connection.execute('BEGIN IMMEDIATE')
                delegation_columns.forward(connection, self.states[POSITION][1])
                connection.execute('COMMIT')
                self.assertEqual(self.sums(connection), before)
                connection.close()

    def test_every_row_is_nulled_before_the_drop(self):
        connection = self.store(BEFORE)
        self.fill(connection)
        seen = []
        original = delegation_columns._rebuild

        def watch(connection, table, definition, attached):
            seen.append((table, connection.execute(
                f'SELECT count(*) FROM {table} WHERE ' + ' OR '.join(f'{column} IS NOT NULL' for column in GONE[table])).fetchone()[0]))
            return original(connection, table, definition, attached)
        delegation_columns._rebuild = watch
        self.addCleanup(setattr, delegation_columns, '_rebuild', original)
        connection.execute('BEGIN IMMEDIATE')
        delegation_columns.forward(connection, self.states[POSITION][1])
        connection.execute('COMMIT')
        self.assertEqual(seen, [('agent_messages', 0), ('browser_turns', 0)])

    def test_the_whole_upgrade_walks_through_with_foreign_keys_on_and_back(self):
        connection = self.store(BEFORE)
        self.fill(connection)
        before = self.sums(connection)
        result = upgrade.apply(connection, paths=self.paths)
        self.assertEqual(result['store'], upgrade.STATES[-1])
        self.assertEqual(read_objects(connection), self.states[-1][1])
        self.assertEqual(self.sums(connection), before)
        self.assertProtected(connection)
        upgrade.revert(connection, to=upgrade.STATES[BEFORE])
        self.assertEqual(read_objects(connection), self.states[BEFORE][1])
        self.assertEqual(self.sums(connection), before)

    def test_a_message_can_be_written_once_the_delegation_tables_are_gone(self):
        connection = self.store(BEFORE)
        self.fill(connection)
        upgrade.apply(connection, paths=self.paths)
        event = connection.execute("INSERT INTO inbox_events(source_type,source_id,event_type,summary,created_at) "
                                   "VALUES('agent_messages','new','m','s',?)", (NOW,)).lastrowid
        connection.execute("INSERT INTO agent_messages(id,event_id,sender_id,recipient_id,thread_id,body,created_at,current_sender_id,"
                           "current_recipient_id) VALUES('new',?,'agent','owner','m0','hi',?,'agent','owner')", (event, NOW))
        self.assertEqual(connection.execute('SELECT count(*) FROM agent_messages').fetchone()[0], 4)


if __name__ == '__main__':
    unittest.main()
