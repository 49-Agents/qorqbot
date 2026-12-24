"""``tasks_update`` with ``evidence``, and the outcomes the compact ``tasks_get`` shows, over the real proof check."""
from dataclasses import replace
import unittest

import test_clause_rules as rules

from qorqut.domains.tasks.ports import HostProof
from qorqut.intake_contracts import CompactReceipt
from qorqut.transport.mcp_presentation import present
from qorqut_operations.contracts import new_id, plain
from qorqut_operations.records import public_ids

LATER, PAST = rules.LATER, rules.PAST
EARLY, MIDDLE = '2026-11-01T00:00:00.000000Z', '2026-11-02T00:00:00.000000Z'


class TaskProgressTests(unittest.TestCase):
    setUp_rules = rules.ClauseRuleTests.setUp
    setUp_submissions = rules.ClauseRuleTests.setUp_submissions
    agent = rules.ClauseRuleTests.agent
    coordinator = rules.ClauseRuleTests.coordinator
    call = rules.ClauseRuleTests.call
    task = rules.ClauseRuleTests.task
    outcome = rules.ClauseRuleTests.outcome
    satisfy = rules.ClauseRuleTests.satisfy
    comment = rules.ClauseRuleTests.comment
    count = rules.ClauseRuleTests.count
    sql = rules.ClauseRuleTests.sql

    def setUp(self):
        self.setUp_rules()
        self.tasks.ports = replace(self.tasks.ports, proof=HostProof(self.app))

    # -- helpers ---------------------------------------------------------------------------------------------------

    def update(self, task_id='work', **args):
        return self.app.invoke(self.worker, 'tasks_update', {'scope': 'global', 'task_id': task_id, **args},
                               {'idempotency_key': new_id()})

    def receipt(self):
        return self.call('tasks_create', {'title': 'Sent ' + new_id()}).receipt_id

    def entry(self, outcome, kind='receipt', identity=None, **extra):
        return {'outcome_id': outcome if isinstance(outcome, str) else outcome['id'],
                'evidence': {'kind': kind, 'id': identity or self.receipt()}, **extra}

    def progress(self, *entries, **args):
        result = self.update(evidence=list(entries), **args)
        self.assertEqual(result.status, 'ok', result.error)
        data = plain(result.data)
        CompactReceipt.model_validate(data)
        return data

    def public(self, identity):
        with self.db.transaction() as uow:
            return public_ids.public_for(uow.connection, identity)

    def stored(self, outcome):
        with self.db.read() as uow:
            return dict(uow.connection.execute('SELECT * FROM task_outcomes WHERE id=?', (outcome['id'],)).fetchone())

    def records(self, outcome):
        with self.db.read() as uow:
            return [dict(row) for row in uow.connection.execute(
                'SELECT * FROM task_outcome_evidence WHERE outcome_id=? ORDER BY rowid', (outcome['id'],))]

    def block(self, outcome):
        self.call('tasks_outcome_report', {'task_id': 'work', 'outcome_id': outcome['id'],
            'expected_outcome_revision': outcome['revision'], 'evidence_key': outcome['evidence_key'],
            'reference': 'waiting', 'label': 'unverified', 'blocker': 'The bank is closed',
            'next_actor_id': self.worker.principal_id, 'next_check_at': LATER})

    def assert_saved(self, data, *outcomes):
        self.assertEqual([item['outcome'] for item in data['saved']], [self.public(o['id']) for o in outcomes], data)

    # -- the view --------------------------------------------------------------------------------------------------

    def test_compact_get_shows_every_outstanding_outcome(self):
        opened, blocked, done = self.outcome(key='open'), self.outcome(key='blocked'), self.outcome(key='done')
        self.block(blocked)
        self.satisfy(done)
        result = self.app.invoke(self.worker, 'tasks_get', {'scope': 'global', 'task_id': 'work'})
        shown = present('tasks_get', result.to_dict(), arguments={})['data']['task']['outcomes']
        common = {'evidence_requirement': 'Read it back', 'next_actor_id': self.worker.principal_id,
                  'next_actor_name': self.stored_name(), 'next_check_at': LATER}
        self.assertEqual({item['id']: item for item in shown}, {
            opened['id']: {'id': opened['id'], 'revision': opened['revision'], 'evidence_key': opened['evidence_key'],
                           'description': 'open', 'state': 'open', **common},
            blocked['id']: {'id': blocked['id'], 'description': 'blocked', 'state': 'blocked',
                            'revision': self.stored(blocked)['revision'], 'evidence_key': blocked['evidence_key'],
                            'blocker': 'The bank is closed', **common}})

    def stored_name(self):
        with self.db.read() as uow:
            return uow.repository('principals').get(self.worker.principal_id)['display_name']

    # -- the write -------------------------------------------------------------------------------------------------

    def test_evidence_alone_or_with_a_change_and_neither_is_refused(self):
        first, second = self.outcome(key='one'), self.outcome(key='two')
        self.assert_saved(self.progress(self.entry(first)), first)
        data = self.progress(self.entry(second), changes={'title': 'Lease sent'})
        self.assert_saved(data, second)
        self.assertEqual(plain(self.call('tasks_get', {'task_id': 'work'}).data)['task']['title'], 'Lease sent')
        refused = self.update()
        self.assertEqual((refused.status, refused.error['code']), ('error', 'validation_error'))

    def test_a_refused_change_saves_nothing(self):
        outcome = self.outcome()
        result = self.update(evidence=[self.entry(outcome)], changes={'status': 'done'})
        self.assertEqual(result.error['code'], 'unresolved_outcomes')
        self.assertEqual(self.records(outcome), [])

    def test_worker_report_leaves_the_outcome_open_and_the_task_unclosable(self):
        outcome = self.outcome()
        self.progress(self.entry(outcome))
        self.assertEqual(self.stored(outcome)['state'], 'open')
        self.assertEqual([row['label'] for row in self.records(outcome)], ['worker_reported'])
        closed = self.app.invoke(self.worker, 'tasks_complete', {'scope': 'global', 'task_id': 'work'},
                                 {'idempotency_key': new_id()})
        self.assertEqual(closed.error['code'], 'unresolved_outcomes')

    def test_a_blocked_outcome_stays_blocked(self):
        outcome = self.outcome()
        self.block(outcome)
        self.progress(self.entry(outcome))
        self.assertEqual((self.stored(outcome)['state'], self.stored(outcome)['blocker']),
                         ('blocked', 'The bank is closed'))

    def test_refused_entries_leave_the_valid_one(self):
        valid, unproven, late, settled = (self.outcome(key=key) for key in ('valid', 'unproven', 'late', 'settled'))
        other = self.task()
        foreign = self.outcome(other['id'], 'foreign')
        self.satisfy(settled)
        data = self.progress(self.entry(unproven, identity='zzzzzz'), self.entry(late, next_check_at=PAST),
                             self.entry(settled), self.entry(foreign), self.entry('zzzzzz'), self.entry(valid))
        self.assert_saved(data, valid)
        self.assertEqual(data['missing'], [
            {'outcome': self.public(unproven['id']), 'kind': 'result', 'fields': ['evidence']},
            {'outcome': self.public(late['id']), 'kind': 'result', 'fields': ['next_check_at']}])
        reasons = {item['outcome']: item['reason'] for item in data['conflicts']}
        self.assertEqual(set(reasons), {self.public(settled['id']), self.public(foreign['id']), 'zzzzzz'})
        self.assertTrue(reasons['zzzzzz'].startswith('not_found'))
        self.assertEqual(reasons[self.public(foreign['id'])], reasons['zzzzzz'])
        self.assertEqual(self.records(foreign), [])
        for identity, code in (('not an id', 'validation_error'), (new_id(), 'not_found')):
            self.assertEqual(self.update(evidence=[self.entry(identity)]).error['code'], code)

    def test_an_unusable_next_actor_is_missing(self):
        bad, good = self.outcome(key='bad'), self.outcome(key='good')
        data = self.progress(self.entry(bad, next_actor_id=new_id()), self.entry(good))
        self.assert_saved(data, good)
        self.assertEqual(data['missing'][0]['fields'], ['next_actor_id'])

    def test_an_outcome_cannot_prove_itself(self):
        outcome = self.outcome()
        data = self.progress(self.entry(outcome, 'outcome', outcome['id']))
        self.assertEqual(data['missing'][0]['fields'], ['evidence'])

    def test_a_repeat_writes_one_record_and_new_next_values_a_second(self):
        outcome, receipt = self.outcome(), self.receipt()
        entry = self.entry(outcome, identity=receipt)
        first = self.progress(entry)['saved']
        same = {**entry, 'next_actor_id': self.worker.principal_id, 'next_check_at': LATER}
        self.assertEqual(self.progress(same)['saved'], first)
        self.assertEqual(len(self.records(outcome)), 1)
        moved = {**entry, 'next_check_at': rules.FUTURE}
        self.assertNotEqual(self.progress(moved)['saved'], first)
        self.assertEqual(len({row['reference'] for row in self.records(outcome)}), 1)
        self.assertEqual((len(self.records(outcome)), self.stored(outcome)['next_check_at']), (2, rules.FUTURE))
        with self.db.read() as uow:
            current = dict(uow.connection.execute('SELECT * FROM task_outcomes WHERE id=?', (outcome['id'],)).fetchone())
        self.satisfy(current)
        self.assertEqual(self.progress(entry)['conflicts'], [])
        self.assertEqual(self.progress(moved)['conflicts'][0]['outcome'], self.public(outcome['id']))

    # -- event_state -----------------------------------------------------------------------------------------------

    def test_event_state_handled_when_every_outcome_is_settled(self):
        outcome = self.outcome()
        self.satisfy(outcome)
        self.assertEqual(self.progress(self.entry(outcome))['event_state'], 'handled')

    def test_event_state_blocked_when_one_is_blocked(self):
        first, second = self.outcome(key='one'), self.outcome(key='two')
        self.block(second)
        self.assertEqual(self.progress(self.entry(first))['event_state'], 'blocked')

    def test_event_state_partial_when_some_evidence_exists(self):
        self.outcome(key='two')
        self.assertEqual(self.progress(self.entry(self.outcome(key='one')))['event_state'], 'partial')

    def test_event_state_open_when_nothing_is_recorded(self):
        outcome = self.outcome()
        self.assertEqual(self.progress(self.entry(outcome, identity='zzzzzz'))['event_state'], 'open')

    def test_event_state_open_on_a_task_without_outcomes(self):
        data = self.progress(self.entry('zzzzzz'))
        self.assertEqual([item['outcome'] for item in data['conflicts']], ['zzzzzz'])
        self.assertEqual(data['event_state'], 'open')

    # -- what proves -----------------------------------------------------------------------------------------------

    def reply(self, **args):
        self.comment(**args)
        with self.db.read() as uow:
            return uow.connection.execute("SELECT id FROM thread_messages WHERE kind='comment' "
                                          'ORDER BY rowid DESC LIMIT 1').fetchone()[0]

    def test_an_owner_visible_reply_of_an_agent_is_proof(self):
        outcome = self.outcome()
        self.assert_saved(self.progress(self.entry(outcome, 'reply', self.reply())), outcome)

    def test_a_relayed_or_older_reply_is_not_proof(self):
        self.sql("UPDATE installation SET management_coordinator_id=? WHERE id='service'", self.worker.principal_id)
        older = self.reply()
        outcome = self.outcome()
        relayed = self.reply(for_owner=False, relay={'kind': 'explicit_owner_statement', 'text': 'Sent.'})
        data = self.progress(self.entry(outcome, 'reply', older), self.entry(outcome, 'reply', relayed))
        self.assertEqual([item['fields'] for item in data['missing']], [['evidence'], ['evidence']], data)

    def test_work_after_the_owner_input_counts_before_the_outcome_was_recorded(self):
        receipt = self.receipt()
        self.sql('INSERT INTO intake_ledger(source_kind,source_id,owner_principal_id,input_at,created_at,updated_at) '
                 "VALUES('owner_note','task-note:n1',?,?,?,?)", self.owner, EARLY, MIDDLE, MIDDLE)
        added = plain(self.call('tasks_outcome_add', {'task_id': 'work', 'outcome_key': 'asked', 'description': 'asked',
            'source_ref': 'owner-note:task-note:n1#clause:c1', 'evidence_key': 'test:asked',
            'evidence_requirement': 'Read it back', 'next_actor_id': self.worker.principal_id,
            'next_check_at': LATER}).data)['task']
        from_owner = next(item for item in added['outcomes'] if item['outcome_key'] == 'asked')
        plain_one = self.outcome(key='other')
        data = self.progress(self.entry(from_owner, identity=receipt), self.entry(plain_one, identity=receipt))
        self.assert_saved(data, from_owner)
        self.assertEqual(data['missing'][0]['fields'], ['evidence'])

    def test_without_a_proof_check_evidence_is_refused(self):
        outcome = self.outcome()
        self.tasks.ports = replace(self.tasks.ports, proof=None)
        result = self.update(evidence=[self.entry(outcome)])
        self.assertEqual(result.error['code'], 'operation_unavailable')
        self.assertEqual(self.update(changes={'title': 'Still works'}).status, 'ok')


if __name__ == '__main__':
    unittest.main()
