"""The service's real start registers the tables the owner's attention tags follow, so the first request already has them."""
import unittest

import no_real_clients  # noqa: F401 - before every product import
import qorqut.attention_queue as attention_queue
import qorqut.reply_notifications as reply_notifications

from private_thread_runtime import fill_row
from test_extension_runtime import EXAMPLE, RuntimeCase


class StartTests(RuntimeCase):
    FOLDER = EXAMPLE

    def test_the_service_registers_the_tables_of_the_queue_the_replies_and_the_detail_at_start(self):
        from qorqut.service.runtime import build_runtime
        runtime = build_runtime(self.export, paths=self.paths, make_tables=True)         # the service's start, before serving
        self.addCleanup(runtime.database.close)
        changes = runtime.database.assembly.change_publisher
        every = (attention_queue.TABLES | reply_notifications.ITEM_TABLES | reply_notifications.COMMUNICATION_TABLES
                 | attention_queue.DETAIL_TABLES)
        self.assertTrue(every <= changes.watched_tables())
        self.assertIs(runtime.changes, changes)
        events = changes.subscribe()
        before = changes.tables_version(['owner_conversation_messages', 'jobs'])
        with runtime.database.transaction() as uow:
            fill_row(uow.connection, 'owner_conversation_messages')
        self.assertNotEqual(changes.tables_version(['owner_conversation_messages', 'jobs']), before)
        kinds = []
        while not events.queue.empty():
            kinds.extend(events.queue.get_nowait()['kinds'])
        self.assertIn('attention', kinds)
        # The tags of the real routes follow these tables and not the global write counter.
        tag = attention_queue.queue_version(runtime, changes)
        with runtime.database.transaction() as uow:
            fill_row(uow.connection, 'idempotency_receipts')
        self.assertEqual(attention_queue.queue_version(runtime, changes), tag)


if __name__ == '__main__':
    unittest.main()
