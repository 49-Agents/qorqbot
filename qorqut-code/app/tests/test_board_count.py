"""The count of the Todo board is kept while nothing it rests on has changed, and counted again as soon as something has."""
from datetime import datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, new_id

from qorqut.agents import attention
from qorqut.extensions import Extension

from private_thread_runtime import card
from test_extension_runtime import EXAMPLE, RuntimeCase

STAMP = '2026-11-10T12:00:00.000000Z'


class Hooked(Extension):
    id = 'hooked'

    def __init__(self, tables=None):
        self.private_signoff_tables = tables

    def private_signoffs(self):
        return {}


class CountTablesTests(unittest.TestCase):
    def test_a_check_that_does_not_name_its_tables_leaves_them_unknown(self):
        found = lambda *extensions: attention.count_tables(SimpleNamespace(extensions=extensions))
        self.assertEqual(found(Extension()), attention.COUNT_TABLES)
        self.assertEqual(found(Hooked({'hooked_rows'})), attention.COUNT_TABLES | {'hooked_rows'})
        self.assertIsNone(found(Hooked({'hooked_rows'}), Hooked()))

    def test_the_start_names_an_extension_that_does_not_say_which_tables_it_reads(self):
        watched = SimpleNamespace(watch_tables=lambda names: None)
        with self.assertLogs('qorqut.agents.attention', 'WARNING') as logged:
            attention.watch(watched, SimpleNamespace(extensions=(Extension(), Hooked())))
        self.assertEqual(len(logged.output), 1)
        self.assertIn('hooked', logged.output[0])
        with self.assertNoLogs('qorqut.agents.attention', 'WARNING'):
            attention.watch(watched, SimpleNamespace(extensions=(Extension(), Hooked({'hooked_rows'}))))


class BoardCountTests(RuntimeCase):
    FOLDER = EXAMPLE
    KEEP = ('whatsapp', 'slack', 'imessage')      # with their own ``private_signoffs`` checks
    runtime = None

    def setUp(self):
        super().setUp()
        if self.runtime is None:                    # composed as for the service, but no background pass runs
            from qorqut.service.runtime import build_runtime
            type(self).runtime = build_runtime(self.export, paths=self.paths, make_tables=True)
            self.addClassCleanup(self.runtime.database.close)
        self.db, self.agent = self.runtime.database, self.created['agents']['ordubashy']
        self.board = self.runtime.application.ordubashy_attention
        self.now = datetime.now(timezone.utc).replace(hour=12)
        self.board.clock = lambda: self.now
        with self.db.transaction() as uow:
            uow.connection.execute('DELETE FROM attention_memberships')
        self.board.forget_count(self.agent)
        self.task = self.make('Open work')
        counting = mock.patch.object(self.board, '_count', wraps=self.board._count)
        self.counts = counting.start()
        self.addCleanup(counting.stop)

    def make(self, title, status='open', **columns):
        """A Global Task on the board."""
        identity = new_id()
        with self.db.transaction() as uow:
            uow.repository('tasks', project_id=None).insert({'id': identity, 'title': title, 'status': status,
                'created_by': self.created['owner_principal_id'], 'created_at': STAMP, 'updated_at': STAMP, **columns})
            self.board.enter(uow, self.agent, {'type': 'task', 'id': identity, 'project_id': None}, STAMP, self.agent, STAMP)
        return identity

    def write(self, sql, *values):
        with self.db.transaction() as uow:
            uow.connection.execute(sql, values)

    def modes(self, uow=None):
        if uow is None:
            with self.db.read() as uow:
                return self.modes(uow)
        return {item['ref']['id']: item['mode'] for item in self.board.counted_tasks(uow, self.agent)}

    def recounted(self):
        """What the board counts now, which must have taken exactly one new count."""
        before = self.counts.call_count
        found = self.modes()
        self.assertEqual(self.counts.call_count, before + 1)
        self.assertEqual(self.modes(), found)
        self.assertEqual(self.counts.call_count, before + 1)
        return found

    def block(self, task, blocker):
        self.write("INSERT INTO relationships(project_id,id,from_type,from_id,to_type,to_id,role,created_at,updated_at) "
                   "VALUES(NULL,?,'task',?,'task',?,'blocked_by',?,?)", new_id(), task, blocker, STAMP, STAMP)

    def wait_for_owner(self, task):
        """A question to the owner that the Task waits for."""
        asked = card(SimpleNamespace(database=self.db, coordinator=SimpleNamespace(principal_id=self.agent)), {}, at=STAMP,
                     state='pending', execution=None)
        self.write("INSERT INTO signoff_source_links(id,signoff_id,source_type,source_id,source_namespace,created_by,created_at) "
                   "VALUES(?,?,'task',?,'global',?,?)", new_id(), asked, task, self.agent, STAMP)

    def test_it_reads_only_declared_tables(self):
        blocked = self.make('Blocked', 'blocked')
        self.block(blocked, self.task)
        self.make('Snoozed', snoozed_until=(self.now + timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%S.%fZ'))
        self.wait_for_owner(self.make('Asks the owner'))
        seen = set()

        def authorizer(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ and table and database == 'main':
                seen.add(table)
            return sqlite3.SQLITE_OK
        with self.db.read() as uow:
            uow.connection.set_authorizer(authorizer)
            try:
                self.assertEqual(self.modes(uow), {self.task: 'normal'})
            finally:
                uow.connection.set_authorizer(None)
            stored = {name for name, in uow.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual((seen & stored) - attention.COUNT_TABLES, set())
        self.assertTrue({'tasks', 'relationships', 'signoffs', 'signoff_source_links', 'projects'} <= seen, seen)
        self.assertTrue(attention.COUNT_TABLES <= stored & self.runtime.changes.watched_tables())

    def test_a_second_count_reads_no_task_and_every_change_is_counted(self):
        self.assertEqual(self.recounted(), {self.task: 'normal'})
        with self.db.read() as uow:
            statements = []
            uow.connection.set_trace_callback(statements.append)
            first = self.board.counted_tasks(uow, self.agent)
            uow.connection.set_trace_callback(None)
        self.assertEqual(statements, [])
        first.clear()                                       # the list is the caller's own
        self.assertEqual(self.modes(), {self.task: 'normal'})
        self.write('UPDATE tasks SET status=? WHERE id=?', 'blocked', self.task)
        self.assertEqual(self.recounted(), {self.task: 'reassess'})
        blocker = new_id()
        self.write('INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) '
                   "VALUES(NULL,?,'Elsewhere','open',?,?,?)", blocker, self.agent, STAMP, STAMP)
        self.assertEqual(self.recounted(), {self.task: 'reassess'})
        self.block(self.task, blocker)
        self.assertEqual(self.recounted(), {})
        self.write('DELETE FROM relationships WHERE from_id=?', self.task)
        self.assertEqual(self.recounted(), {self.task: 'reassess'})
        self.wait_for_owner(self.task)
        self.assertEqual(self.recounted(), {})
        self.write("UPDATE tasks SET status='open' WHERE id=?", self.task)
        self.write('DELETE FROM signoff_source_links')
        self.assertEqual(self.recounted(), {self.task: 'normal'})
        self.write('DELETE FROM attention_memberships')
        self.assertEqual(self.recounted(), {})
        self.runtime.changes.publish_wildcard()             # another process wrote
        self.recounted()

    def test_time_alone_ends_a_count(self):
        until = self.now + timedelta(minutes=5)
        self.write('UPDATE tasks SET snoozed_until=? WHERE id=?', until.strftime('%Y-%m-%dT%H:%M:%S.%fZ'), self.task)
        self.assertEqual(self.recounted(), {})
        self.now = until
        self.assertEqual(self.recounted(), {self.task: 'normal'})
        self.write("UPDATE tasks SET status='waiting',due=? WHERE id=?", (self.now + timedelta(days=1)).date().isoformat(), self.task)
        self.assertEqual(self.recounted(), {})
        self.now = self.now.replace(hour=0, minute=0) + timedelta(days=1)
        self.assertEqual(self.recounted(), {self.task: 'reassess'})
        with mock.patch.object(attention, 'COUNT_SECONDS', 0):
            before = self.counts.call_count
            self.modes()
            self.assertEqual(self.counts.call_count, before + 1)

    def test_a_unit_sees_its_own_write_and_an_older_snapshot_is_not_kept_as_new(self):
        self.recounted()
        with self.assertRaises(ZeroDivisionError), self.db.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET status='done' WHERE id=?", (self.task,))
            self.assertEqual(self.modes(uow), {})
            1 / 0
        self.assertEqual(self.modes(), {self.task: 'normal'})

        def body(uow):
            uow.connection.execute('SELECT 1 FROM tasks').fetchone()     # the snapshot begins here
            self.write("UPDATE tasks SET status='done' WHERE id=?", self.task)
            return self.modes(uow)
        self.assertEqual(self.db.write_if_needed(body, operation='test'), {self.task: 'normal'})
        self.assertEqual(self.recounted(), {})

    def test_an_unreadable_access_and_an_unknown_marker_are_not_kept(self):
        refused = mock.Mock(side_effect=DomainError('forbidden', 'No'))
        with mock.patch.object(self.runtime.application.policy, 'context_for', refused):
            self.assertEqual(self.modes(), {})
        self.assertEqual(self.recounted(), {self.task: 'normal'})
        with mock.patch.object(self.runtime.agentic_view, 'change_marker', return_value=None):
            before = self.counts.call_count
            self.modes(), self.modes()
            self.assertEqual(self.counts.call_count, before + 2)

    def test_many_rows_are_decoded_as_one_is(self):
        with self.db.read() as uow:
            tasks = uow.repository('tasks', project_id=None)
            self.assertEqual(tasks.get_many([self.task, 'missing']), {self.task: tasks.get(self.task)})
            self.assertEqual(uow.repository('tasks', project_id='elsewhere').get_many([self.task]), {})


if __name__ == '__main__':
    unittest.main()
