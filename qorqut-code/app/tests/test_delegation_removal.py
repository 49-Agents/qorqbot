"""The removal of durable delegation's tables: reversible in the upgrade chain, the export before it, and the settled leftovers."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from qorqut.instance_paths import InstancePaths
from qorqut.extensions import ExtensionSet
from qorqut.migration import delegation_export, delegation_leftovers, delegation_tables, upgrade
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.inventory import read_objects
from qorqut_operations.storage.sqlfunctions import install_sql_functions

BEFORE = upgrade.STATES.index(delegation_tables.NAME) - 1
NOW = '2026-12-18T00:00:00Z'


class Case(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.paths = InstancePaths(self.directory / 'instance', {})
        self.states = upgrade.chain(ExtensionSet(()), tables=())

    def store(self, index, name='operations.sqlite3'):
        path = self.directory / name
        database = Database(path, assembly=self.states[index][0])
        database.initialize_target()
        database.close()
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        return connection

    def fill(self, connection):
        """One assignment with everything that hung on it, and the inbox event that announced it."""
        run = connection.execute
        run("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('agent','agent','Ordubashy',?,?)", (NOW, NOW))
        run("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,status,profile_json,created_at,updated_at) "
            "VALUES('agent','agent','ordubashy','/tmp/o','active','{}',?,?)", (NOW, NOW))
        run("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('owner','human','Owner',?,?)", (NOW, NOW))
        run("INSERT INTO operational_assignments(id,parent_principal_id,scope_json,objective,plan_json,plan_revision,"
            "allowed_operations_json,resource_bounds_json,selected_model,reasoning_effort,state,max_attempts,created_at,updated_at) "
            "VALUES('a1','agent','{}','Do it','[]',1,'[]','{}','m','low','queued',3,?,?)", (NOW, NOW))
        run("INSERT INTO operational_assignment_events(id,assignment_id,sequence,execution_generation,actor_principal_id,event_type,"
            "payload_json,created_at) VALUES('e1','a1',1,0,'agent','created','{}',?)", (NOW,))
        run("INSERT INTO inbox_events(source_type,source_id,event_type,summary,created_at) VALUES('operational_assignments','a1','assigned','s',?)", (NOW,))
        run("INSERT INTO inbox_events(source_type,source_id,event_type,summary,created_at) VALUES('calendar','c1','due','s',?)", (NOW,))
        for event in (1, 2):
            run("INSERT INTO inbox_deliveries(event_id,agent_id) VALUES(?, 'agent')", (event,))


class ChainTests(Case):
    def test_the_tables_are_in_every_state_before_and_gone_in_the_last(self):
        for index in range(BEFORE + 1):
            names = {name for kind, name in self.states[index][1] if kind == 'table'}
            self.assertTrue(set(delegation_tables.TABLES) <= names, index)
        last = {name for kind, name in self.states[-1][1] if kind == 'table'}
        self.assertFalse(set(delegation_tables.TABLES) & last)

    def test_forward_drops_the_tables_and_backward_recreates_them_exactly(self):
        connection = self.store(BEFORE)
        self.assertEqual(read_objects(connection), self.states[BEFORE][1])
        result = upgrade.apply(connection, paths=self.paths)
        self.assertEqual(result['store'], upgrade.STATES[-1])
        self.assertEqual(read_objects(connection), self.states[-1][1])
        names = {name for (name,) in connection.execute("SELECT name FROM sqlite_master")}
        self.assertFalse(names & set(delegation_tables.TABLES))
        upgrade.revert(connection, to=upgrade.STATES[BEFORE])
        self.assertEqual(read_objects(connection), self.states[BEFORE][1])


class ExportTests(Case):
    def test_rows_are_written_without_the_credential_and_a_store_without_the_tables_writes_nothing(self):
        connection = self.store(BEFORE)
        self.fill(connection)
        destination = self.directory / 'archive' / 'delegation'
        counts = delegation_export.export_delegation(connection, destination)
        self.assertEqual((counts['operational_assignments'], counts['operational_assignment_events'],
                          counts['inbox_events_assignments']), (1, 1, 1))
        rows = json.loads((destination / 'operational_assignments.json').read_text())
        self.assertEqual([row['id'] for row in rows], ['a1'])
        announced = json.loads((destination / 'inbox_events_assignments.json').read_text())
        self.assertEqual(len(announced[0]['deliveries']), 1)
        # Reading changed nothing.
        self.assertEqual(connection.execute('SELECT count(*) FROM operational_assignments').fetchone()[0], 1)
        # After the upgrade the tables are gone; only the immutable inbox event that announced the assignment is left to list.
        upgrade.apply(connection, paths=self.paths)
        again = delegation_export.export_delegation(connection, self.directory / 'again')
        self.assertEqual({name: count for name, count in again.items() if count}, {'inbox_events_assignments': 1})
        # A store that never had any of it writes nothing.
        fresh = self.store(len(self.states) - 1, name='fresh.sqlite3')
        self.assertEqual(sum(delegation_export.export_delegation(fresh, self.directory / 'none').values()), 0)
        self.assertFalse((self.directory / 'none').exists())

    def test_the_credential_hash_of_a_binding_is_redacted(self):
        self.assertEqual(delegation_export.REDACTED, {'operational_delegation_bindings': ('credential_hash',)})
        connection = sqlite3.connect(':memory:')
        connection.execute('CREATE TABLE operational_delegation_bindings (id TEXT, credential_hash TEXT)')
        connection.execute("INSERT INTO operational_delegation_bindings VALUES('b','secret')")
        counts = delegation_export.export_delegation(connection, self.directory / 'out')
        self.assertEqual(counts['operational_delegation_bindings'], 1)
        text = (self.directory / 'out' / 'operational_delegation_bindings.json').read_text()
        self.assertNotIn('secret', text)


class LeftoverTests(Case):
    def test_unacknowledged_deliveries_of_assignment_events_are_acknowledged_once_and_others_stay(self):
        connection = self.store(BEFORE)
        self.fill(connection)
        self.assertEqual(delegation_leftovers.acknowledge_assignment_deliveries(connection, now=NOW), 1)
        rows = connection.execute('SELECT event_id, acknowledged_at, outcome FROM inbox_deliveries ORDER BY event_id').fetchall()
        self.assertEqual(rows, [(1, NOW, 'delegation removed'), (2, None, None)])
        self.assertEqual(delegation_leftovers.acknowledge_assignment_deliveries(connection, now=NOW), 0)

    def test_the_upgrade_runs_it_before_the_tables_go_and_any_count_is_settled(self):
        connection = self.store(BEFORE)
        self.assertEqual(delegation_leftovers.acknowledge_assignment_deliveries(connection), 0)
        self.fill(connection)
        for number in range(3, 60):
            connection.execute("INSERT INTO inbox_events(source_type,source_id,event_type,summary,created_at) VALUES('operational_assignments',?,'x','s',?)",
                               (f'a{number}', NOW))
            connection.execute("INSERT INTO inbox_deliveries(event_id,agent_id) VALUES(?, 'agent')", (number,))
        upgrade.apply(connection, paths=self.paths)
        pending = connection.execute("SELECT count(*) FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id "
                                     "WHERE e.source_type='operational_assignments' AND d.acknowledged_at IS NULL").fetchone()[0]
        self.assertEqual(pending, 0)


if __name__ == '__main__':
    unittest.main()
