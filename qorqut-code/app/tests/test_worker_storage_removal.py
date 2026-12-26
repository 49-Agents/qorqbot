"""Permanent-worker storage is exported before removal and its schema can be restored."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from qorqut.extensions import ExtensionSet
from qorqut.migration import terminal_control_removal, upgrade
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.inventory import read_objects
from qorqut_operations.storage.sqlfunctions import install_sql_functions


class WorkerStorageRemovalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'operations.sqlite3'
        self.states = upgrade.chain(ExtensionSet(()), tables=())
        before = upgrade.STATES.index('delegation_tables')
        database = Database(self.path, assembly=self.states[before][0])
        database.initialize_target()
        database.close()
        self.connection = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.connection.close)
        install_sql_functions(self.connection)
        self.connection.execute('PRAGMA foreign_keys=ON')
        for identity, role, status, grants in (
            ('owner', 'ordubashy', 'active', ['email-management', 'agent-terminal-control']),
            ('old', 'global-worker', 'retired', ['agent-terminal-control']),
            ('other', 'learning-applier', 'active', ['email-management']),
        ):
            self.connection.execute('INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,?,?,?,?)',
                                    (identity, 'agent', identity, 'now', 'now'))
            profile = {'role': {'id': role}, 'profile_revision': 3,
                       'plugins': [{'id': grant, 'config': {'keep': grant}} for grant in grants]}
            self.connection.execute('INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,status,profile_json,revision,created_at,updated_at) '
                                    'VALUES(?,?,?,?,?,?,3,?,?)',
                                    (identity, identity, identity, '/' + identity, status, json.dumps(profile), 'now', 'now'))
        self.connection.execute("INSERT INTO agent_current_work(agent_id,item_json,work_updated_at,work_reviewed_at) "
                                "VALUES('old','{\"summary\":\"keep in export\"}','now','now')")
        self.connection.execute("INSERT INTO terminal_commands(id,issuer_id,targets_json,action,expires_at,created_at,updated_at) "
                                "VALUES('command','owner','[\"old\"]','start','later','now','now')")
        self.connection.execute("INSERT INTO terminal_actions(id,batch_id,proposer_id,target_id,action,binding_json,state,created_at,updated_at) "
                                "VALUES('action','batch','owner','old','start','{}','completed','now','now')")

    def test_export_unpin_apply_and_revert(self):
        connection = self.connection
        archive = Path(self.directory.name) / 'archive'
        counts = terminal_control_removal.export_terminal_control(connection, archive)
        self.assertEqual(counts, {'terminal_commands': 1, 'terminal_actions': 1, 'profiles': 2})
        self.assertEqual(json.loads((archive / 'terminal_commands.json').read_text())[0]['id'], 'command')
        self.assertEqual(json.loads((archive / 'terminal_actions.json').read_text())[0]['id'], 'action')
        old_profile = json.loads((archive / 'profiles.json').read_text())[0]
        self.assertIn('agent-terminal-control', old_profile['profile_json'])
        self.assertEqual(terminal_control_removal.unpin_terminal_control(connection), 2)
        self.assertEqual(terminal_control_removal.unpin_terminal_control(connection), 0)
        for identity, expected, revision in (('owner', ['email-management'], 4), ('old', [], 4),
                                              ('other', ['email-management'], 3)):
            raw, actual_revision = connection.execute('SELECT profile_json,revision FROM agent_profiles WHERE agent_id=?',
                                                      (identity,)).fetchone()
            profile = json.loads(raw)
            self.assertEqual([grant['id'] for grant in profile['plugins']], expected)
            self.assertEqual((profile['profile_revision'], actual_revision), (revision, revision))
        before = dict(read_objects(connection))
        self.assertEqual(upgrade.apply(connection)['store'], upgrade.STATES[-1])
        after = read_objects(connection)
        for table in ('terminal_commands', 'terminal_actions', 'agent_current_work'):
            self.assertNotIn(('table', table), after)
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        upgrade.revert(connection, to='delegation_tables')
        self.assertEqual(read_objects(connection), before)
        for table in ('terminal_commands', 'terminal_actions', 'agent_current_work'):
            self.assertEqual(connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual(json.loads((archive / 'terminal_commands.json').read_text())[0]['id'], 'command')
