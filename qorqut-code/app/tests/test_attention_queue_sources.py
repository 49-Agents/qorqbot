"""The tables the owner's attention queue and reply notifications read, declared so their tags can follow those tables alone.

A guard runs each build on a populated store under SQLite's authorizer, which names every table a statement reads, and requires
the tables it saw to be declared: a later read of an undeclared table fails here, instead of leaving a tag that answers 304
for a queue that has changed."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest

from qorqut_operations.contracts import InvocationOptions, new_id, plain

import qorqut.attention_queue as attention_queue
import qorqut.reply_notifications as reply_notifications
from qorqut.attention_queue import queue
from qorqut.extensions import Extension, NO_EXTENSIONS
from qorqut.reply_notifications import replies
from qorqut.service.changes import ChangeFeed

import test_signoff_queue_rows as rows
from private_thread_runtime import create, reply, report_task
from test_attention_queue_revalidation import STAMP, Hooked, thread


class Reads(unittest.TestCase):
    """A store with every kind of thing the two builds list, and a way to see which tables a build reads."""
    setUp = rows.QueueRowsTests.setUp
    clone = rows.QueueRowsTests.clone
    management = rows.QueueRowsTests.management

    def populate(self):
        runtime = self.runtime
        reply(runtime, self.question)
        task = report_task(runtime)
        thread(runtime, 'task', task['id'])
        thread(runtime, 'table', new_id())
        thread(runtime, 'reference', new_id())
        thread(runtime, 'project', self.live, self.live)
        coordinator = runtime.coordinator.principal_id
        with runtime.database.transaction() as uow:
            uow.connection.execute('INSERT INTO agent_viewbox_items(id,agent_id,canonical_link,link,title,created_at,placed_at,'
                'placement_sequence) VALUES(?,?,?,?,?,?,?,1)', (new_id(), coordinator, 'https://e/1', 'https://e/1', 'Board item', STAMP, STAMP))
            uow.connection.execute('INSERT INTO native_replies(id,agent_id,provider,conversation_id,archive_id,identity_kind,identity_key,'
                'completion_sequence,receipt_id,raw_offset,raw_length,completed_at,indexed_at,preview) VALUES(?,?,?,?,?,?,?,1,?,0,1,?,?,?)',
                (new_id().replace('-', '') * 2, coordinator, 'claude', 'c', 'a', 'native_id', 'k', 'r', STAMP, STAMP, 'A finished reply'))
        at = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        created = runtime.application.invoke(runtime.owner, 'reminders_create', {'text': 'Call back', 'at': at},
                                              InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(created.status, 'ok', plain(created.error))
        later = datetime.now(timezone.utc) + timedelta(minutes=10)
        runtime.reminders.clock = lambda: later
        with runtime.database.transaction() as uow:
            self.assertEqual(runtime.reminders.reconcile(uow)['fired'], 1)

    def tables(self):
        with self.runtime.database.read() as uow:
            return {row[0] for row in uow.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def read_by(self, build):
        """The tables of the store that ``build()`` reads, by the authorizer of every connection it uses."""
        seen = set()
        reply_notifications._SHARED.clear()

        def authorizer(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ and table:
                seen.add(table)
            return sqlite3.SQLITE_OK
        database = self.runtime.database
        connect = database._connect

        def watched():
            connection = connect()
            connection.set_authorizer(authorizer)
            return connection
        database._connect = watched
        for connection in list(database._pool):
            connection.set_authorizer(authorizer)
        try:
            build()
        finally:
            database._connect = connect
            for connection in list(database._pool):
                connection.set_authorizer(None)
        return seen & self.tables()

    def undeclared(self, build, declared):
        return self.read_by(build) - declared


class DeclaredTablesTests(Reads):
    def setUp(self):
        super().setUp()
        self.populate()
        self.queue_tables = attention_queue.TABLES | reply_notifications.ITEM_TABLES
        self.reply_tables = reply_notifications.ITEM_TABLES | reply_notifications.COMMUNICATION_TABLES

    def test_declared_tables_are_tables_of_the_store(self):
        self.assertTrue((self.queue_tables | self.reply_tables) <= self.tables())

    def test_the_queue_reads_only_declared_tables_with_and_without_the_management_port(self):
        for present in (False, True):
            with self.subTest(management_port=present):
                self.management(present)
                seen = self.read_by(lambda: queue(self.runtime, self.owner))
                self.assertEqual(seen - self.queue_tables, set())
                self.assertEqual(('management_routing' in seen), present)
                self.assertTrue({'signoffs', 'reminders', 'agent_viewbox_items', 'owner_conversation_messages', 'native_replies'} <= seen, seen)

    def test_the_reply_notifications_read_only_declared_tables(self):
        for present in (False, True):
            with self.subTest(management_port=present):
                self.management(present)
                seen = self.read_by(lambda: replies(self.runtime, self.owner, True, 0))
                self.assertEqual(seen - self.reply_tables, set())
                self.assertTrue({'agent_messages', 'owner_conversations', 'native_reads', 'signoffs'} <= seen, seen)

    def test_the_queue_does_not_read_what_it_does_not_show(self):
        self.management(True)
        seen = self.read_by(lambda: queue(self.runtime, self.owner))
        self.assertEqual(seen & {'jobs', 'signoff_notes', 'signoff_attention', 'signoff_report_tasks', 'agent_messages'}, set())

    def test_the_guard_notices_a_read_of_a_table_nobody_declared(self):
        original = reply_notifications._items

        def reading_more(runtime, ctx, uow):
            uow.connection.execute('SELECT COUNT(*) FROM jobs').fetchone()
            return original(runtime, ctx, uow)
        reply_notifications._items = reading_more
        self.addCleanup(setattr, reply_notifications, '_items', original)
        reply_notifications._SHARED.clear()
        self.assertEqual(self.undeclared(lambda: queue(self.runtime, self.owner), self.queue_tables), {'jobs'})
        self.assertEqual(self.undeclared(lambda: replies(self.runtime, self.owner, True, 0), self.reply_tables), {'jobs'})


class Quiet(Extension):
    id = 'quiet'


class HookTablesTests(unittest.TestCase):
    def runtime(self, *extensions):
        return SimpleNamespace(selection=SimpleNamespace(extensions=extensions))

    def test_extensions_without_a_hook_add_nothing(self):
        self.assertEqual(reply_notifications.hook_tables(self.runtime()), frozenset())
        self.assertEqual(reply_notifications.hook_tables(SimpleNamespace(selection=NO_EXTENSIONS)), frozenset())
        self.assertEqual(reply_notifications.hook_tables(self.runtime(Quiet())), frozenset())

    def test_a_hook_that_declares_its_tables_adds_them(self):
        found = reply_notifications.hook_tables(self.runtime(Quiet(), Hooked({'one_table'}), Hooked(frozenset({'two_table'}))))
        self.assertEqual(found, frozenset({'one_table', 'two_table'}))

    def test_a_hook_that_does_not_declare_them_is_not_known_to_read_anything_in_particular(self):
        self.assertIsNone(reply_notifications.hook_tables(self.runtime(Hooked({'one_table'}), Hooked())))
        self.assertIsNone(Extension.reply_notification_tables)

    def test_the_version_follows_the_declared_tables_or_falls_back_to_every_write(self):
        changes = ChangeFeed()
        declared, undeclared = self.runtime(Hooked({'one_table'})), self.runtime(Hooked())
        attention_queue.watch(changes, declared.selection)
        before = reply_notifications.items_version(declared, changes)
        changes.publish_commit(captured=[], operation='unit', project_id=None, wrote=True)      # a write nobody watches
        self.assertEqual(reply_notifications.items_version(declared, changes), before)
        changes.publish_commit(captured=[], operation='unit', project_id=None, wrote=True, touched_tables=['one_table'])
        self.assertNotEqual(reply_notifications.items_version(declared, changes), before)
        before = reply_notifications.items_version(undeclared, changes)
        changes.publish_commit(captured=[], operation='unit', project_id=None, wrote=True)
        self.assertNotEqual(reply_notifications.items_version(undeclared, changes), before)
        self.assertEqual(reply_notifications.items_version(undeclared, changes), list(changes.database_version()))

    def test_watching_registers_every_table_of_the_builds_the_detail_and_the_hooks(self):
        changes = ChangeFeed()
        attention_queue.watch(changes, SimpleNamespace(extensions=(Hooked({'one_table'}),)))
        every = (attention_queue.TABLES | reply_notifications.ITEM_TABLES | reply_notifications.COMMUNICATION_TABLES
                 | attention_queue.DETAIL_TABLES)
        self.assertEqual(changes.watched_tables(), every | {'one_table'})
        changes = ChangeFeed()
        attention_queue.watch(changes, SimpleNamespace(extensions=(Hooked(),)))
        self.assertEqual(changes.watched_tables(), every)


if __name__ == '__main__':
    unittest.main()
