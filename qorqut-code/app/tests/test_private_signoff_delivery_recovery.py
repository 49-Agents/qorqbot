"""Recover the existing, private delivery of new standalone Signoff comments."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut.inbox.private_conversations import SIGNOFF_MESSAGE
from qorqut.inbox.service import InboxService
from qorqut_operations.contracts import new_id
from qorqut_operations.records import public_inputs
from qorqut_operations.storage.database import Database

from private_thread_runtime import build_runtime, invoke, report_task, source


class PrivateSignoffDeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve() / 'operations.sqlite'  # the temporary folder is behind a symbolic link on macOS
        self.runtime = build_runtime(self.path.parent)
        self.addCleanup(self.runtime.database.close)
        self.inbox = InboxService(self.runtime.application, self.runtime.inbox.domains).register()
        self.signoff = invoke(self.runtime, 'signoffs_input_create', {'request_key': new_id(), 'form': {
            'title': 'Private routing test', 'explanation': 'A synthetic question', 'kind': 'question',
            'selection_mode': 'none'}})['signoff']

    def change_coordinator(self, context):
        identity = context.principal_id if context else None
        with self.runtime.database.transaction() as uow:
            if context == self.runtime.worker:
                # This worker's fixture name stays unique when its role changes.
                uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id','ordubashy') "
                                       "WHERE agent_id=?", (identity,))
            uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'", (identity,))

    def send(self, text='Synthetic private owner comment', **kwargs):
        return invoke(self.runtime, 'owner_conversation_send', {'source': source(self.signoff), 'text': text}, **kwargs)

    def recover(self):
        contexts = {ctx.principal_id: ctx for ctx in (self.runtime.coordinator, self.runtime.worker)}
        with self.runtime.database.transaction() as uow:
            return self.runtime.private_conversations.reconcile_signoff_deliveries(uow, lambda principal: contexts[principal.id])

    def events(self):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute("SELECT * FROM inbox_events WHERE source_type='owner_conversations' ORDER BY id")]

    def event_id(self, item):
        """The stored integer ID behind the public one an inbox row shows."""
        with self.runtime.database.read() as uow:
            return public_inputs.inbox_event_id(uow.connection, item['id'])

    def deliveries(self, event):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute('SELECT * FROM inbox_deliveries WHERE event_id=?', (event['id'],))]

    def test_no_coordinator_retry_and_restart_keep_one_exact_private_event(self):
        self.change_coordinator(None)
        key = new_id()
        first = self.send(key=key)['message']
        self.assertEqual(first, self.send(key=key)['message'])
        event, = self.events()
        self.assertEqual(self.deliveries(event), [])
        self.assertNotIn(first['body'], event['visibility_json'])
        self.assertEqual(json.loads(event['visibility_json'])[SIGNOFF_MESSAGE],
                         {'id': first['id'], 'sequence': first['sequence']})
        self.assertEqual(self.recover(), 0)
        self.runtime.database.close()
        new_db = Database(self.path, assembly=self.runtime.database.assembly).open_existing()
        self.addCleanup(new_db.close)
        self.runtime.database = self.runtime.application.database = self.runtime.signoffs.database = new_db
        self.change_coordinator(self.runtime.coordinator)
        self.assertEqual(self.recover(), 1)
        self.assertEqual(self.recover(), 0)
        self.assertEqual(self.events(), [event])
        items = invoke(self.runtime, 'inbox_list', ctx=self.runtime.coordinator)['items']
        pending = next(item for item in items if self.event_id(item) == event['id'])
        self.assertEqual(pending['owner_message'], {'id': first['id'], 'sequence': first['sequence']})
        self.assertEqual(pending['source'], source(self.signoff))
        private = invoke(self.runtime, 'owner_conversation_get', {'source': source(self.signoff)}, ctx=self.runtime.coordinator)
        self.assertEqual([message['id'] for message in private['messages']], [first['id']])
        with new_db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM signoff_submissions').fetchone()[0], 0)
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM signoff_notes').fetchone()[0], 0)

    def test_replacement_has_current_access_and_acknowledged_work_does_not_reopen(self):
        self.send()
        event, = self.events()
        self.assertEqual([row['agent_id'] for row in self.deliveries(event)], [self.runtime.coordinator.principal_id])
        self.change_coordinator(self.runtime.worker)
        with patch.object(self.runtime.application.policy, 'resolve', side_effect=self.deny_private_read):
            self.assertEqual(self.recover(), 0)
        self.assertEqual(self.recover(), 1)
        self.assertEqual([row['agent_id'] for row in self.deliveries(event)], [self.runtime.worker.principal_id])
        old = invoke(self.runtime, 'inbox_list', ctx=self.runtime.coordinator)['items']
        self.assertFalse(any(self.event_id(item) == event['id'] for item in old))
        result = invoke(self.runtime, 'inbox_acknowledge', {'event_ids': [event['id']]}, ctx=self.runtime.worker)
        self.assertEqual(result['acknowledged'], [event['id']])
        self.change_coordinator(self.runtime.coordinator)
        self.assertEqual(self.recover(), 0)
        self.assertEqual(self.events(), [event])
        self.assertEqual([row['agent_id'] for row in self.deliveries(event)], [self.runtime.worker.principal_id])
        self.assertIsNotNone(self.deliveries(event)[0]['acknowledged_at'])

    @staticmethod
    def deny_private_read(ctx, descriptor, targets, uow):
        from qorqut_operations.contracts import PolicyDecision
        return PolicyDecision('deny' if descriptor.name == 'owner_conversation_get' else 'allow', 'test',
                              {'global_capability': descriptor.global_capability})

    def test_old_unmarked_events_and_other_private_sources_are_not_replayed(self):
        self.change_coordinator(None)
        task = report_task(self.runtime)
        invoke(self.runtime, 'owner_conversation_send', {'source': {'type': 'task', **task}, 'text': 'Different path'})
        self.assertEqual(self.events(), [])
        sent = self.send()['message']
        event, = self.events()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute('''INSERT INTO inbox_events(project_id,source_type,source_id,source_revision,actor_id,
                event_type,summary,visibility_json,created_at) VALUES(NULL,'owner_conversations',?,?,?,?,?,?,?)''',
                (event['source_id'], event['source_revision'], event['actor_id'], 'private_message', event['summary'],
                 json.dumps({'source': source(self.signoff)}), sent['created_at']))
        self.change_coordinator(self.runtime.coordinator)
        self.assertEqual(self.recover(), 1)
        self.assertEqual(self.deliveries(self.events()[1]), [])


if __name__ == '__main__':
    unittest.main()
