"""The ``status`` counts of ``inbox_list``: what each counts, and that a read changes nothing. Synthetic data only."""
import sqlite3
import unittest
from unittest.mock import patch

from qorqut.inbox import status
from qorqut.intake_contracts import InboxStatus
from qorqut.transport.mcp_presentation import present
from qorqut_operations.contracts import new_id

import test_inbox_resolve_messages as messages
import test_signoff_submissions as submissions

NO_ASK = messages.NO_ASK
PAST = '2000-01-01T00:00:00Z'


class InboxStatusTests(unittest.TestCase):
    agent = messages.OwnerMessageTests.agent
    coordinator = messages.OwnerMessageTests.coordinator
    ok = messages.OwnerMessageTests.ok
    work = messages.OwnerMessageTests.work
    reply = messages.OwnerMessageTests.reply
    sql = messages.OwnerMessageTests.sql
    one = messages.OwnerMessageTests.one
    event = messages.OwnerMessageTests.event
    note = messages.OwnerMessageTests.note
    thread = messages.OwnerMessageTests.thread
    turn = messages.OwnerMessageTests.turn
    listed = messages.OwnerMessageTests.listed
    call = messages.OwnerMessageTests.call
    resolve = messages.OwnerMessageTests.resolve
    post = submissions.SubmissionTests.post
    posted = submissions.SubmissionTests.posted
    submit = submissions.SubmissionTests.submit

    def setUp(self):
        messages.OwnerMessageTests.setUp(self)
        self.start('2026-11-01T00:00:00.000000Z')

    def start(self, at):
        self.sql("INSERT OR REPLACE INTO intake_start(id,started_at) VALUES('service',?)", at)

    def status(self, ctx=None, **args):
        found = self.ok(self.app.invoke(ctx or self.worker, 'inbox_list', {'scope': 'global', **args}))['status']
        InboxStatus.model_validate(found)
        return found

    def assert_counts(self, **expected):
        found = self.status()
        self.assertEqual({key: found[key] for key in expected}, expected)

    def answered(self, notes='Please send it.'):
        """A Signoff the owner answered: its inbox row."""
        signoff = self.posted(self.worker, key=new_id())
        self.ok(self.submit(signoff, notes=notes))
        return next(row for row in self.listed()['items'] if row['source_id'] == signoff['id'])

    def record(self, row, items, **args):
        return self.resolve(items, event_id=row['id'], expected_version=row['source_version'], **args)

    # ----- unaccounted ---------------------------------------------------------------------------------------------

    def test_a_message_on_each_channel_counts_until_it_is_recorded_and_complete(self):
        self.assert_counts(unaccounted=0)
        row = self.answered()
        self.assert_counts(unaccounted=1)  # its response note is not a second message
        sources = [self.note('n', self.event('tasks', 'work', 'updated')), {'kind': 'owner_thread', 'id': 'thread:q'},
                   self.turn(self.worker.principal_id)]
        self.thread()
        self.assert_counts(unaccounted=4)
        self.resolve([NO_ASK], source=sources[0])
        self.assert_counts(unaccounted=4)  # recorded, but not declared complete
        for left, source in zip((3, 2, 1), sources):
            self.resolve([NO_ASK], source=source, complete=True)
            self.assert_counts(unaccounted=left)
        self.sql("UPDATE signoff_submission_state SET status='processing',lease_until=?,generation=1", PAST)
        self.assert_counts(unaccounted=1)  # a claim that ran out
        self.record(row, [self.work()], complete=True)
        self.assert_counts(unaccounted=0, needs_attention=0, blank_acknowledged=0)

    def test_what_did_not_reach_ordubashy_or_is_older_does_not_count(self):
        peer = self.agent('session')
        self.note('n', self.event('tasks', 'work', 'updated', to=peer))
        self.note('silent', None)
        self.turn(peer.principal_id)
        self.turn(self.worker.principal_id, redacted=1)
        self.assert_counts(unaccounted=0)
        self.turn(self.worker.principal_id, key='older')
        self.assert_counts(unaccounted=1)
        with self.db.transaction() as uow:
            uow.connection.execute('DROP TRIGGER intake_start_immutable')
            uow.connection.execute("UPDATE intake_start SET started_at='2026-11-03T00:00:00.000000Z'")
        self.assert_counts(unaccounted=0)

    def test_a_message_whose_recording_failed_still_counts(self):
        source = self.turn(self.worker.principal_id)
        receipt = self.resolve([{'kind': 'result', 'text': 'Send it', 'evidence': {'kind': 'receipt', 'id': 'none'}}],
                               source=source, complete=True)
        self.assertEqual(receipt['saved'], [])
        self.assert_counts(unaccounted=1)

    def test_the_events_are_passed_over_once_however_many_cards_the_owner_answered(self):
        def count(answers):
            for _ in range(answers):
                self.answered()
            self.sql("UPDATE signoff_submission_state SET status='handled'")
            ran = []
            with self.db.read() as uow:
                uow.connection.set_trace_callback(ran.append)
                try:
                    return status.unaccounted(self.inbox, self.worker, uow, PAST), len(ran)
                finally:
                    uow.connection.set_trace_callback(None)
        first = count(1)
        self.assertEqual((first[0], count(2)), (0, first))

    # ----- the other counts ----------------------------------------------------------------------------------------

    def test_three_refusals_and_a_reopened_ask_need_attention(self):
        source = self.turn(self.worker.principal_id)
        item = {'kind': 'result', 'text': 'Send it', 'evidence': {'kind': 'receipt', 'id': 'none'}}
        for expected in (0, 0, 1):
            self.resolve([item], source=source)
            self.assert_counts(needs_attention=expected)
        row = self.answered()
        self.record(row, [self.work('dependency', 'Wait for it', ref={'type': 'task', 'id': 'work'})], complete=True)
        with self.db.transaction() as uow:
            messages.dependency_ended(uow, ref_type='task', ref_id='work', good=False, actor_id=None)
        self.assert_counts(needs_attention=2, unaccounted=2)

    def test_a_blank_acknowledgement_raises_only_its_own_count(self):
        self.ok(self.submit(self.posted(self.worker)))
        self.assert_counts(needs_owner=0, unaccounted=0, needs_attention=0, blank_acknowledged=1)

    def test_needs_owner_counts_decisions_questions_and_blockers(self):
        self.posted(self.worker, key='report')  # only to be read and acknowledged
        self.assert_counts(needs_owner=0)
        self.posted(self.worker, key='question', form={'kind': 'question', 'title': 'Which?', 'explanation': 'Choose.'})
        self.assert_counts(needs_owner=1)
        self.policy.modes['tasks_update'] = 'signoff'
        proposed = self.app.invoke(self.worker, 'tasks_update', {'scope': 'global', 'task_id': 'work',
                                   'changes': {'title': 'Other words'}}, {'idempotency_key': new_id()})
        self.assertEqual(proposed.status, 'signoff_required', proposed.error)
        self.assert_counts(needs_owner=2)
        self.resolve([self.work('blocker', 'Needs the code', next_actor_id=self.owner)],
                     source=self.turn(self.worker.principal_id))
        self.assert_counts(needs_owner=3)

    def test_another_agent_gets_only_new(self):
        peer = self.agent('session')
        self.assertEqual(self.status(peer), {'new': 0})
        self.event('tasks', 'work', 'updated', to=peer)
        shown = present('inbox_list', self.app.invoke(peer, 'inbox_list', {'scope': 'global'}).to_dict())['data']
        self.assertEqual(shown['status'], {'new': 0})  # the event is older than the last read

    # ----- new and its mark ----------------------------------------------------------------------------------------

    def test_new_counts_from_the_last_list_read_which_claims_nothing(self):
        row = self.answered()  # this listed once
        self.assert_counts(new=0)
        before = self.one('SELECT status,generation,claimed_by FROM signoff_submission_state')
        signoff = self.posted(self.worker, key='second')
        self.ok(self.submit(signoff, notes='And this.'))
        self.turn(self.worker.principal_id, indexed='2099-01-01T00:00:00.000000Z')
        self.ok(self.app.invoke(self.worker, 'inbox_list', {'scope': 'global', 'event_id': row['id']}))
        self.assert_counts(new=2)  # written earlier, indexed since; the detail read moved no mark
        self.assert_counts(new=1)  # only the chat message, whose time here lies ahead
        self.assertEqual(self.one('SELECT status,generation,claimed_by FROM signoff_submission_state'), before)
        self.assertEqual(self.one('SELECT count(*) FROM inbox_deliveries WHERE acknowledged_at IS NOT NULL'), (0,))

    def test_a_read_whose_mark_cannot_be_saved_still_answers(self):
        self.status()
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff, notes='Please.'))
        with patch.object(self.app, 'ensure_writes_open', side_effect=sqlite3.OperationalError('database is locked')):
            self.assertEqual(self.status()['new'], 1)
        self.assertEqual((self.status()['new'], self.status()['new']), (1, 0))


if __name__ == '__main__':
    unittest.main()
