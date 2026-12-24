"""Discard rollback must preserve an accepted payload, receipt, and inbox delivery."""
from contextlib import closing
import sqlite3
import unittest

from qorqut.migration import upgrade
from qorqut_operations.contracts import DomainError, new_id
import test_signoff_submissions as fixture


class SignoffSubmissionRollbackReceiptTests(unittest.TestCase):
    setUp = fixture.SubmissionTests.setUp
    agent = fixture.SubmissionTests.agent
    coordinator = fixture.SubmissionTests.coordinator
    post = fixture.SubmissionTests.post
    posted = fixture.SubmissionTests.posted
    submit = fixture.SubmissionTests.submit
    read_submission = fixture.SubmissionTests.read_submission
    inbox_result = fixture.SubmissionTests.inbox_result
    item = fixture.SubmissionTests.item
    ok = fixture.SubmissionTests.ok

    def test_discard_cannot_break_original_receipt_or_inbox_reference(self):
        card = self.posted(self.worker)
        key, note = new_id(), 'Retain every word in the original owner instruction. ' * 120
        first = self.ok(self.submit(card, key, notes=note))
        identity = first['signoff']['decision']['submission_id']
        original_event = self.item(card['id'])
        self.assertEqual(original_event['submission_id'], identity)

        # The app has no active transactions or live workers; the offline
        # transform is exercised using a separate connection to this fixture.
        with closing(sqlite3.connect(self.db.path, isolation_level=None)) as connection:
            before = list(connection.iterdump())
            with self.assertRaises(DomainError):
                upgrade.revert(connection, to='watcher_runs', discard_rows=True)
            self.assertFalse(connection.in_transaction)
            self.assertEqual(list(connection.iterdump()), before)
            self.assertEqual(upgrade.inspect(connection)['store'], upgrade.STATES[-1])

        replay = self.ok(self.submit(card, key, notes=note))
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['signoff'], first['signoff'])
        self.assertEqual(self.read_submission(card, identity)['payload']['notes'], note)
        self.assertEqual(self.item(card['id']), original_event)


if __name__ == '__main__':
    unittest.main()
