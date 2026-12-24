"""The coordinator's board reminder is an oversight pass: team capacity, stalled work and research."""
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import qorqut_agentic
from qorqut_agentic.behavior import attention
from qorqut_agentic.behavior.instructions import from_catalog

CATALOG = Path(qorqut_agentic.__file__).parent / 'resources/defaults/operations/runtime-instructions'
TASK = {'id': 'own', 'project_id': None, 'title': 'Own task', 'status': 'open', 'workers': [],
        'workers_omitted': 0, 'user_needed': False}


class OversightTextTests(unittest.TestCase):
    def setUp(self):
        self.instructions = from_catalog(lambda name: (CATALOG / name).read_text())

    def snapshot(self, team):
        return {'candidates': [TASK], 'parked': [], 'board_more': 0, 'team': team}

    def test_the_coordinator_gets_the_oversight_pass_with_team_data(self):
        team = {'available': ['Harbor', 'Cedar'], 'stalled_count': 7, 'blocked_count': 1, 'blocked': [
            {'id': 'stuck', 'project_id': None, 'title': 'Stuck task', 'status': 'blocked', 'workers': ['Harbor'],
             'updated_at': '2026-11-17T08:00:00.000000Z'}], 'stalled': [
            {'id': 'held', 'project_id': 'project', 'title': 'Held task', 'status': 'working', 'workers': ['Scout'],
             'updated_at': '2026-11-18T08:00:00.000000Z'}]}
        for kind in ('board_normal', 'board_reassess'):
            text = attention.render(kind, self.snapshot(team), instructions=self.instructions)
            self.assertTrue(text.startswith('Oversight pass.'), kind)
            self.assertNotIn('create more agents', text)
            self.assertIn('Use sessions for new work that needs an agent', text)
            self.assertIn('independent work in parallel when useful', text)
            self.assertNotIn('todo_focus', text)
            self.assertNotIn('signoff', text.lower())
            self.assertIn('Available agents (active workers with no open or working Task): ["Harbor","Cedar"]', text)
            self.assertIn('no update for 10 minutes or more', text)
            self.assertIn('"title":"Held task"', text)
            self.assertIn('- more stalled Tasks exist', text)
            self.assertIn('Delegated Tasks that are blocked', text)
            self.assertIn('"title":"Stuck task"', text)
            self.assertNotIn('- more blocked Tasks exist', text)
            self.assertIn('Tasks to review', text)
            self.assertNotIn('that you could hand over', text)
            self.assertLess(text.index('Oversight pass.'), text.index('Todo snapshot'))

    def test_an_idle_team_and_no_stalled_work_are_stated(self):
        text = attention.render('board_normal', self.snapshot({'available': [], 'stalled': [], 'stalled_count': 0}),
                                instructions=self.instructions)
        self.assertIn('Available agents (active workers with no open or working Task): none', text)
        self.assertIn('up to 10 shown): none', text)
        self.assertIn('check whether you can clear the blocker): none', text)


class TeamDataTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript('''
            CREATE TABLE principals (id TEXT, display_name TEXT);
            CREATE TABLE projects (id TEXT, archived_at TEXT);
            CREATE TABLE crm_entries (record_task_id TEXT, record_project_id TEXT, removed INTEGER);
            CREATE TABLE tasks (id TEXT, project_id TEXT, title TEXT, status TEXT, created_at TEXT, updated_at TEXT, due TEXT,
                snoozed_until TEXT, worker_ids_json TEXT, fields_json TEXT, archived INTEGER DEFAULT 0);''')
        for agent in ('coordinator', 'scout', 'harbor', 'cedar'):
            self.conn.execute('INSERT INTO principals VALUES(?,?)', (agent, agent.title()))
        patch('qorqut.agents.global_scope.active_role_holders', return_value=['cedar', 'harbor', 'scout']).start()
        self.addCleanup(patch.stopall)

    def task(self, identity, status, workers, updated, snoozed=None):
        self.conn.execute('INSERT INTO tasks(id,title,status,updated_at,snoozed_until,worker_ids_json,fields_json) '
                          'VALUES(?,?,?,?,?,?,?)', (identity, identity, status, updated, snoozed, json.dumps(workers), '{}'))

if __name__ == '__main__':
    unittest.main()
