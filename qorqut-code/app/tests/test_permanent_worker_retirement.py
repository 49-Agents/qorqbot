"""Any-install retirement keeps other roles and hands over open work."""
import json
import sqlite3
import unittest

from qorqut.migration import retire_permanent_workers as retire


class RetirementDataTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''
            CREATE TABLE installation(id TEXT PRIMARY KEY,management_coordinator_id TEXT,owner_principal_id TEXT);
            INSERT INTO installation VALUES('service','manager','owner');
            CREATE TABLE agent_profiles(agent_id TEXT PRIMARY KEY,name TEXT,workspace TEXT,status TEXT,profile_json TEXT,
                                        revision INTEGER DEFAULT 1,updated_at TEXT);
            CREATE TABLE native_session_owners(agent_id TEXT PRIMARY KEY,desired_state TEXT);
            CREATE TABLE tasks(project_id TEXT,id TEXT,title TEXT,status TEXT,archived INTEGER,worker_ids_json TEXT,
                               revision INTEGER DEFAULT 1,updated_at TEXT,PRIMARY KEY(project_id,id));
            CREATE TABLE relationships(id TEXT PRIMARY KEY,project_id TEXT,from_type TEXT,from_id TEXT,to_type TEXT,
                                       to_id TEXT,role TEXT,revision INTEGER DEFAULT 1,updated_at TEXT);
            CREATE TABLE reminders(id TEXT PRIMARY KEY,recipient_id TEXT,authority_principal_id TEXT,text TEXT,state TEXT,
                                   generation INTEGER,current_occurrence_id TEXT,next_at TEXT,snoozed_until TEXT,defer_until TEXT,
                                   revision INTEGER,updated_at TEXT);
            CREATE TABLE reminder_occurrences(id TEXT PRIMARY KEY,closed_at TEXT,close_reason TEXT);
            CREATE TABLE browser_cleanup_enrollments(agent_id TEXT,reminder_id TEXT);
        ''')
        for identity, role, status in [('manager', 'ordubashy', 'active'), ('worker', 'global-worker', 'active'),
                                       ('old-manager', 'ordubashy', 'inactive'), ('founder', 'founder', 'retired'),
                                       ('session', 'session', 'inactive'), ('watcher', 'watcher', 'inactive'),
                                       ('applier', 'learning-applier', 'retired'), ('expert', 'expert', 'inactive')]:
            profile = json.dumps({'role': {'id': role}, 'scope': {'kind': 'ecosystem'}, 'status': status})
            self.db.execute('INSERT INTO agent_profiles(agent_id,name,workspace,status,profile_json) VALUES(?,?,?,?,?)',
                            (identity, identity, '/workspace/' + identity, status, profile))

    def test_report_counts_only_cards_that_will_close_and_keeps_pending_briefs(self):
        from qorqut.migration.session_schedules import _close_removed_cards

        self.db.execute("CREATE TABLE signoffs(id TEXT, operation_name TEXT, state TEXT, proposer_agent_id TEXT, "
                        "proposer_principal_id TEXT, status_revision INTEGER, updated_sequence INTEGER, "
                        "updated_at TEXT, error_json TEXT, execution_json TEXT)")
        self.db.execute("CREATE TABLE change_sequences(name TEXT, value INTEGER)")
        self.db.execute("INSERT INTO change_sequences VALUES('signoffs', 10)")
        self.db.executemany("INSERT INTO signoffs VALUES(?,?,?,?,?,?,?,?,?,?)", [
            ('brief', 'brief_submit', 'pending', 'manager', 'manager', 1, 5, 'then', None, '{}'),
            ('other', 'workflow_schedule_set', 'pending', 'manager', 'manager', 1, 6, 'then', None, '{}')])
        before = self.db.execute("SELECT * FROM signoffs WHERE id='brief'").fetchone()
        self.assertEqual(retire.inspect(self.db)['removed_tool_cards'], 1)
        _close_removed_cards(self.db)
        self.assertEqual(self.db.execute("SELECT * FROM signoffs WHERE id='brief'").fetchone(), before)
        self.assertEqual(self.db.execute("SELECT state FROM signoffs WHERE id='other'").fetchone(), ('conflicted',))

    def test_selects_roles_without_retiring_current_or_special_agents(self):
        self.assertEqual({row['agent_id'] for row in retire.selected_profiles(self.db)}, {'worker', 'old-manager', 'founder'})
        self.db.executemany('INSERT INTO native_session_owners VALUES(?,?)', [('worker', 'running'), ('manager', 'running')])
        report = {'profiles': retire.selected_profiles(self.db)}
        retire.retire_profiles(self.db, report, 'now')
        self.assertEqual(self.db.execute("SELECT status,json_extract(profile_json,'$.status') FROM agent_profiles WHERE agent_id='worker'").fetchone(),
                         ('retired', 'inactive'))
        self.assertEqual(self.db.execute("SELECT desired_state FROM native_session_owners WHERE agent_id='worker'").fetchone()[0], 'stopped')
        self.assertEqual(self.db.execute("SELECT desired_state FROM native_session_owners WHERE agent_id='manager'").fetchone()[0], 'running')
        revision = self.db.execute("SELECT revision FROM agent_profiles WHERE agent_id='worker'").fetchone()[0]
        retire.retire_profiles(self.db, {'profiles': retire.selected_profiles(self.db)}, 'later')
        self.assertEqual(self.db.execute("SELECT revision FROM agent_profiles WHERE agent_id='worker'").fetchone()[0], revision)

    def test_open_tasks_move_both_assignment_forms_without_changing_other_assignees(self):
        self.db.executemany('INSERT INTO tasks(project_id,id,title,status,archived,worker_ids_json) VALUES(?,?,?,?,?,?)', [
            ('p', 'list', 'List', 'open', 0, '["worker","someone-else"]'),
            ('p', 'edge', 'Edge', 'waiting', 0, '[]'), ('p', 'closed', 'Closed', 'done', 0, '["worker"]')])
        self.db.execute("INSERT INTO relationships(id,project_id,from_type,from_id,to_type,to_id,role) "
                        "VALUES('edge-1','p','task','edge','agent','worker','assigned_to')")
        report = retire.inspect(self.db)
        self.assertEqual({row['id'] for row in report['tasks']}, {'list', 'edge'})
        retire.hand_over_tasks(self.db, report, 'now')
        values = {row[0]: json.loads(row[1]) for row in self.db.execute('SELECT id,worker_ids_json FROM tasks')}
        self.assertEqual(values['list'], ['someone-else', 'manager'])
        self.assertEqual(values['edge'], ['manager'])
        self.assertEqual(values['closed'], ['worker'])
        self.assertEqual(self.db.execute("SELECT to_id FROM relationships WHERE id='edge-1'").fetchone()[0], 'manager')

    def test_due_reminder_is_reissued_and_worker_cleanup_is_cancelled(self):
        self.db.executemany('INSERT INTO reminders VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', [
            ('due', 'worker', 'owner', 'An open reminder', 'due', 1, 'occ', None, None, None, 1, 'old'),
            ('clean', 'worker', 'owner', 'Daily browser cleanup: close tabs', 'scheduled', 1, None, 'tomorrow', None, None, 1, 'old'),
            ('watch', 'watcher', 'owner', 'Watch', 'scheduled', 1, None, 'tomorrow', None, None, 1, 'old')])
        self.db.execute("INSERT INTO reminder_occurrences VALUES('occ',NULL,NULL)")
        self.db.execute("INSERT INTO browser_cleanup_enrollments VALUES('worker','clean')")
        report = retire.inspect(self.db)
        retire.hand_over_reminders(self.db, report, 'now')
        self.assertEqual(self.db.execute("SELECT recipient_id,state,current_occurrence_id,next_at,generation FROM reminders WHERE id='due'").fetchone(),
                         ('manager', 'scheduled', None, 'now', 2))
        self.assertEqual(self.db.execute("SELECT close_reason FROM reminder_occurrences WHERE id='occ'").fetchone()[0], 'recipient_changed')
        self.assertEqual(self.db.execute("SELECT state FROM reminders WHERE id='clean'").fetchone()[0], 'cancelled')
        self.assertEqual(self.db.execute("SELECT recipient_id,state FROM reminders WHERE id='watch'").fetchone(), ('watcher', 'scheduled'))


if __name__ == '__main__':
    unittest.main()
