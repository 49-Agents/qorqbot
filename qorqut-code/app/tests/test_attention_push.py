"""A commit that changes what the owner's replies show is pushed to the dashboard as the change kind ``attention``; one that
touches only other tables is not."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import no_real_clients  # noqa: F401 - before every product import
import qorqut.attention_queue as attention_queue
import qorqut.reply_notifications as reply_notifications
from qorqut.extensions import NO_EXTENSIONS
from qorqut.service.changes import ChangeFeed

from private_thread_runtime import build_runtime, fill_row
from test_attention_queue_revalidation import Hooked

SOURCES = {'owner_conversation_messages', 'owner_conversation_reads', 'native_replies', 'native_reads', 'agent_messages'}


class AttentionKindTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        self.changes = runtime.database.assembly.change_publisher
        attention_queue.watch(self.changes, NO_EXTENSIONS)
        self.events = self.changes.subscribe()

    def drain(self):
        found = []
        while not self.events.queue.empty():
            found.append(self.events.queue.get_nowait())
        return found

    def write(self, table):
        with self.runtime.database.transaction() as uow:
            if table == 'agent_profiles':
                uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.icon','star') WHERE agent_id=?",
                                       (self.runtime.coordinator.principal_id,))
            else:
                fill_row(uow.connection, table)
        return self.drain()

    def test_the_reply_sources_are_the_tables_that_raise_it(self):
        self.assertEqual(reply_notifications.ATTENTION_TABLES, SOURCES)
        self.assertTrue(SOURCES <= (reply_notifications.ITEM_TABLES | reply_notifications.COMMUNICATION_TABLES))

    def test_a_commit_touching_a_reply_source_publishes_attention(self):
        for table in sorted(SOURCES):
            with self.subTest(table=table):
                events = self.write(table)
                self.assertEqual(len(events), 1, events)
                self.assertIn('attention', events[0]['kinds'])
                self.assertEqual(self.changes.version('attention', 'global'), events[0]['seq'])

    def test_a_commit_touching_any_other_table_does_not(self):
        others = (attention_queue.TABLES | reply_notifications.ITEM_TABLES | reply_notifications.COMMUNICATION_TABLES) - SOURCES
        for table in sorted(others | {'inbox_events', 'jobs', 'idempotency_receipts'}):
            with self.subTest(table=table):
                events = self.write(table)
                self.assertNotIn('attention', [kind for event in events for kind in event['kinds']])

    def test_a_commit_touching_only_tables_nobody_watches_publishes_nothing(self):
        for table in ('jobs', 'idempotency_receipts'):
            with self.subTest(table=table):
                self.assertEqual(self.write(table), [])

    def test_it_is_global_whatever_project_a_route_asks_for(self):
        self.write('owner_conversation_messages')
        self.assertEqual(set(self.changes.route_versions(('attention',), 'some-project')), {('attention', 'global')})
        self.assertEqual(self.changes.route_versions(('attention',), None)[('attention', 'global')],
                         self.changes.version('attention', 'global'))

    def test_the_tables_a_reply_hook_reads_for_its_own_messages_raise_it_but_the_shared_ones_do_not(self):
        changes = ChangeFeed()
        attention_queue.watch(changes, SimpleNamespace(extensions=(Hooked({'hook_messages', 'agent_profiles', 'principals'}),)))
        events = changes.subscribe()
        changes.publish_commit(captured=[], operation='unit', project_id=None, touched_tables=['agent_profiles', 'principals'])
        self.assertTrue(events.queue.empty())
        changes.publish_commit(captured=[], operation='unit', project_id=None, touched_tables=['hook_messages'])
        self.assertIn('attention', events.queue.get_nowait()['kinds'])

    def test_a_hook_that_declares_nothing_raises_nothing_of_its_own(self):
        changes = ChangeFeed()
        attention_queue.watch(changes, SimpleNamespace(extensions=(Hooked(),)))
        events = changes.subscribe()
        changes.publish_commit(captured=[], operation='unit', project_id=None, touched_tables=['hook_messages'])
        self.assertTrue(events.queue.empty())


if __name__ == '__main__':
    unittest.main()
