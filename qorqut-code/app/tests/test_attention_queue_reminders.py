"""The due reminders of the owner's attention queue: the same reminders, in the same order, with the same fields as the reminder
list gives, but without resolving the item each one links to, which the queue never shows."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, Principal, new_id, plain

from qorqut.attention_queue import queue
from qorqut.schedules.engine import ScheduleEngine

from private_thread_runtime import build_runtime, create, with_schedules

SHOWN = ('reminder_id', 'occurrence_id', 'revision', 'text', 'updated_at')


class DueReminderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = with_schedules(build_runtime(Path(directory.name)))
        self.addCleanup(runtime.database.close)
        self.resolved = []

        def resolve(ctx, item, uow):
            self.resolved.append(item['id'])
            if item['id'] == self.hidden:
                raise DomainError('not_found', 'Focus item is unavailable')
            return {'label': 'A linked item'}
        runtime.focus.resolve = resolve                 # the fixture has no Focus service; a link reads through this one
        self.linked, self.hidden = create(runtime, title='Readable')['id'], new_id()
        self.soon = datetime.now(timezone.utc) + timedelta(minutes=5)
        self.ids = {}
        # Two unlinked, one linked and readable; a link that becomes unreadable later; one not due yet.
        for name, link in (('plain', None), ('another', None), ('linked', {'type': 'signoff', 'id': self.linked, 'project_id': None})):
            self.ids[name] = self.remind(name, link=link)
        self.ids['hidden'] = self.remind('hidden', link={'type': 'signoff', 'id': self.linked, 'project_id': None})
        with runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE reminders SET linked_item_json=json_set(linked_item_json,'$.id',?) WHERE id=?",
                                   (self.hidden, self.ids['hidden']))
        self.ids['later'] = self.remind('later', minutes=60)
        self.fire(self.soon + timedelta(minutes=5))
        self.assertEqual(len(self.due_ids()), 4)
        self.resolved.clear()

    def fire(self, now):
        """Let the engine claim every slot that is due at ``now`` (its first pass stores the slots, the next one fires them)."""
        self.runtime.reminders.clock = lambda: now
        engine = ScheduleEngine(self.runtime, clock=lambda: now, interval=2.0)
        for _ in range(3):
            engine.tick()

    def due_ids(self):
        with self.runtime.database.read() as uow:
            return [r[0] for r in uow.connection.execute("SELECT id FROM reminders WHERE current_occurrence_id IS NOT NULL")]

    def remind(self, text, link=None, minutes=5, at=None):
        at = (at or datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        created = self.runtime.application.invoke(self.runtime.owner, 'schedules_message_set',
            {'shape': 'reminder', 'target': 'owner', 'text': text, 'when': {'kind': 'once', 'at': at},
             **({'linked_item': link} if link else {})}, InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(created.status, 'ok', plain(created.error))
        return plain(created.data)['schedule']['id']

    def old(self, ctx):
        """The due reminders as the queue listed them: every page of the reminder list."""
        runtime, found, args = self.runtime, [], {'states': ['due'], 'all_scopes': True, 'limit': 100}
        with runtime.database.read() as uow:
            while True:
                page = runtime.reminders.list(ctx, args, InvocationOptions(), uow)
                found.extend({key: row[key] for key in SHOWN} for row in page['reminders'])
                if not page['next_cursor']:
                    return found
                args['cursor'] = page['next_cursor']

    def new(self, ctx):
        with self.runtime.database.read() as uow:
            return [{key: row[key] for key in SHOWN} for row in self.runtime.reminders.due_for_queue(ctx, uow)]

    def test_it_lists_the_same_due_reminders_with_the_same_fields_as_the_reminder_list(self):
        old, new = self.old(self.runtime.owner), self.new(self.runtime.owner)
        self.assertEqual(new, old)
        self.assertEqual({row['text'] for row in new}, {'plain', 'another', 'linked', 'hidden'})
        self.assertTrue(all(row['occurrence_id'] for row in new))
        self.assertTrue({self.linked, self.hidden} <= set(self.resolved))       # the old path read every link

    def test_it_resolves_no_link(self):
        self.resolved.clear()
        self.assertEqual(len(self.new(self.runtime.owner)), 4)
        self.assertEqual(self.resolved, [])

    def test_more_than_a_page_of_them_come_in_the_same_order(self):
        runtime = self.runtime
        for number in range(110):
            self.remind(f'extra {number}', at=self.soon + timedelta(minutes=15))
        self.fire(self.soon + timedelta(minutes=30))
        old, new = self.old(runtime.owner), self.new(runtime.owner)
        self.assertGreater(len(old), 100)
        self.assertEqual(new, old)

    def test_a_caller_the_reminder_list_refuses_is_refused_the_same_way(self):
        runtime = self.runtime
        with runtime.database.read() as uow:
            for ctx in (replace(runtime.owner, principal=Principal(new_id(), 'human')),):     # a human who is not the owner
                with self.assertRaises(DomainError) as old:
                    runtime.reminders.list(ctx, {'states': ['due'], 'all_scopes': True, 'limit': 100}, InvocationOptions(), uow)
                with self.assertRaises(DomainError) as new:
                    runtime.reminders.due_for_queue(ctx, uow)
                self.assertEqual((new.exception.code, str(new.exception)), (old.exception.code, str(old.exception)))
        # An agent sees only its own, which here is nothing: the same empty list.
        self.assertEqual(self.new(runtime.coordinator), self.old(runtime.coordinator))

    def test_the_queue_is_the_same_as_the_one_built_from_the_reminder_list(self):
        runtime = self.runtime
        now = queue(runtime, runtime.owner)
        with patch.object(runtime.reminders, 'due_for_queue',
                          lambda ctx, uow: [{**row, **{key: row[key] for key in SHOWN}} for row in self.old_rows(ctx, uow)]):
            before = queue(runtime, runtime.owner)
        self.assertEqual(now, before)
        self.assertEqual({item['title'] for item in now['items'] if item['kind'] == 'reminder'}, {'plain', 'another', 'linked', 'hidden'})

    def old_rows(self, ctx, uow):
        runtime, found, args = self.runtime, [], {'states': ['due'], 'all_scopes': True, 'limit': 100}
        while True:
            page = runtime.reminders.list(ctx, args, InvocationOptions(), uow)
            found.extend(page['reminders'])
            if not page['next_cursor']:
                return found
            args['cursor'] = page['next_cursor']

    def test_the_queue_resolves_no_link_and_reads_no_table_for_one(self):
        read = set()

        def authorizer(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ and table:
                read.add(table)
            return sqlite3.SQLITE_OK
        database = self.runtime.database
        for connection in list(database._pool):
            connection.set_authorizer(authorizer)
        self.addCleanup(lambda: [connection.set_authorizer(None) for connection in list(database._pool)])
        with database.read() as uow:
            self.runtime.reminders.due_for_queue(self.runtime.owner, uow)
        self.assertEqual(self.resolved, [])
        self.assertTrue({'reminders'} <= read)
        self.assertFalse(read & {'signoffs', 'tasks', 'data_tables', 'focus_cards', 'signoff_notes'}, read)


if __name__ == '__main__':
    unittest.main()
