"""The quiet field write (docs/EXTENSION-CONTRACT.md section 10, rule 18): a value an extension measures is stored on a
record of its own type and tells nobody."""
from types import SimpleNamespace as NS
import unittest

import test_task_change_records as task_store
from qorqut.extension_record_fields import RecordFields
from qorqut_operations.contracts import DomainError
from qorqut_operations.tasks.record_types import FixedRecordTypes, RecordType, RecordTypes

CONNECTION = RecordType('connection', 'network', 'customer', 'Connection', 'Connections',
                        {'met_at': {'type': 'string'}, 'last_contact': {'type': 'date'}},
                        (('met_at', 'Where we met'), ('last_contact', 'Last contact')))
VALUES = {'met_at': 'Lisbon', 'last_contact': '2026-11-20'}
TOLD = ('inbox_events', 'inbox_deliveries', 'thread_messages')


class QuietFieldWriteTests(unittest.TestCase):
    def setUp(self):
        # The store and Task service of the change record tests, where every Task event reaches a second agent.
        self.store = store = task_store.TaskChangeRecordTests('test_comment_needs_no_revision_but_honours_one')
        store.setUp()
        self.addCleanup(store.doCleanups)
        store.tasks.record_types = FixedRecordTypes(RecordTypes([CONNECTION]))
        self.extension = NS(manifest=True, status='ready')
        self.registry = NS(loaded={'network', 'helper'}, get=lambda extension: self.extension)
        self.door = RecordFields(NS(extension_registry=self.registry, database=store.db, application=store.app,
                                    domains=NS(tasks=store.tasks)))
        self.record = store.create(record_type='connection', fields=dict(VALUES), snoozed_until='2099-01-01T09:00:00Z')

    def set(self, values, *, extension='network', task_id=None):
        return self.door.set(extension=extension, project_id=None, task_id=task_id or self.record['id'], values=values)

    def stored(self):
        return self.store.invoke('tasks_get', {'task_id': self.record['id']}).data['task']

    def told(self):
        with self.store.db.read() as uow:
            return [uow.connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in TOLD]

    def refused(self, code, values, **arguments):
        with self.assertRaises(DomainError) as raised:
            self.set(values, **arguments)
        self.assertEqual(raised.exception.code, code, raised.exception.message)

    def test_the_value_and_revision_change_and_nobody_is_told(self):
        told = self.told()
        self.assertGreater(told[0], 0)                                  # the ordinary write that made the record did tell
        self.assertTrue(self.set({'last_contact': '2026-12-20'}))
        after = self.stored()
        self.assertEqual(dict(after['fields']), {**VALUES, 'last_contact': '2026-12-20'})
        self.assertEqual(after['revision'], self.record['revision'] + 1)
        self.assertGreater(after['updated_at'], self.record['updated_at'])
        self.assertEqual((after['snoozed_until'], after['snoozed']), (self.record['snoozed_until'], True))
        self.assertEqual(self.told(), told)
        self.assertFalse(self.set({'last_contact': '2026-12-20'}))
        self.assertEqual(self.stored()['revision'], after['revision'])
        stale = self.store.invoke('tasks_update', {'task_id': self.record['id'], 'changes': {'title': 'Ayla'}},
                                  revision=self.record['revision'])
        self.assertEqual(stale.error['code'], 'revision_conflict')

    def test_only_its_own_record_type_and_fields_with_right_values(self):
        other = self.store.create()
        self.refused('forbidden', {'last_contact': '2026-12-20'}, task_id=other['id'])
        self.refused('forbidden', {'last_contact': '2026-12-20'}, extension='helper')
        self.refused('forbidden', {'birthday': '2026-12-20'})
        self.refused('validation_error', {'last_contact': '20 December'})
        self.refused('not_found', {'last_contact': '2026-12-20'}, task_id='nosuch')
        self.extension.status = 'needs_attention'
        self.refused('forbidden', {'last_contact': '2026-12-20'})
        self.extension.status, self.registry.loaded = 'ready', set()
        self.refused('forbidden', {'last_contact': '2026-12-20'})
        self.assertEqual(self.stored()['revision'], self.record['revision'])


if __name__ == '__main__':
    unittest.main()
