"""The Watcher's runs every 4 hours: when a run is due, the window it reads, and the one report it sends Ordubashy."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest

from qorqut_operations.contracts import DomainError, new_id

from qorqut.watcher.operations import Watcher, report_body
from qorqut.watcher.runs import Runs, cron, kickoff
from qorqut.watcher.schema import NOTE

from test_experience import ExperienceCase

NOW = datetime(2026, 11, 22, 3, 0, 30, tzinfo=timezone.utc)


def at(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


class WatcherCase(ExperienceCase):
    """The watcher's tools and queue on the private-thread test runtime, with the Watcher added."""

    def setUp(self):
        super().setUp()
        self.now = NOW
        self.watcher = self.agent('watcher', 'Watcher')
        contexts = {ctx.principal_id: ctx for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker,
                                                      self.applier, self.watcher)}
        self.runtime.application.policy.context_for = lambda agent, **_: contexts[agent]
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE principals SET display_name='Ordubashy' WHERE id=?", (self.lead,))
        self.watcher_runs = Runs(self.runtime, clock=lambda: self.now, monotonic=lambda: self.tick,
                                 spawn=lambda target, *args: target(*args), environ={}, zone='UTC')
        self.watcher_ops = Watcher(self.runtime, clock=lambda: self.now, runs=self.watcher_runs).register()

    # ----- fixtures --------------------------------------------------------------------------------------------------

    def due(self, force=True):
        with self.runtime.database.transaction() as uow:
            return self.watcher_runs.due(uow, force=force)

    def runs_of(self):
        with self.runtime.database.read() as uow:
            return [uow.repository('watcher_runs').get(row['id']) for row in
                    uow.connection.execute('SELECT id FROM watcher_runs ORDER BY slot, id')]

    def row(self, identity):
        with self.runtime.database.read() as uow:
            return uow.repository('watcher_runs').get(identity)

    def run_row(self, *, state='running', agent_id=None, window_start=None, window_end=None, slot=None):
        identity = new_id()
        window_end = window_end or at(self.now)
        if agent_id is None and state == 'running':
            agent_id = self.watcher.principal_id
        with self.runtime.database.transaction() as uow:
            uow.repository('watcher_runs').insert({
                'id': identity, 'state': state, 'slot': slot or window_end,
                'window_start': window_start or at(self.now - timedelta(hours=1)), 'window_end': window_end,
                'agent_id': agent_id, 'conversation_id': None, 'attempts': 0, 'queued_at': at(self.now - timedelta(hours=1)),
                'started_at': at(self.now) if state == 'running' else None, 'seen_at': None, 'finished_at': None,
                'result_json': None})
        return identity

    def item(self, text='The owner asked for the invoice.', kind='unrecorded_ask', evidence='owner: "Send the invoice."'):
        return {'kind': kind, 'text': text, 'evidence': evidence}

    def report(self, run_id, items, summary='One watch.', ctx=None):
        with self.runtime.database.transaction() as uow:
            plan = self.watcher_ops.report_prepare(ctx or self.watcher, {'run_id': run_id, 'items': items,
                                                                          'summary': summary}, None, uow)
            return self.watcher_ops.report_apply(ctx or self.watcher, plan, uow)

    def read(self, run_id, ctx=None):
        with self.runtime.database.read() as uow:
            return self.watcher_ops.run_get(ctx or self.watcher, {'run_id': run_id}, None, uow)

    def messages(self):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute('SELECT * FROM agent_messages ORDER BY event_id')]

    def items(self, run_id):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute(
                'SELECT * FROM watcher_items WHERE run_id=? ORDER BY position', (run_id,))]

    # ----- what is due -----------------------------------------------------------------------------------------------

    def test_a_run_is_due_every_four_hours_and_only_when_a_watcher_exists(self):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET status='retired' WHERE agent_id=?", (self.watcher.principal_id,))
        self.assertEqual(self.due(), [])
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET status='active' WHERE agent_id=?", (self.watcher.principal_id,))
        queued, = self.due()
        run, = self.runs_of()
        self.assertEqual((run['id'], run['state'], run['slot'], run['window_start'], run['window_end']),
                         (queued, 'queued', '2026-11-22T00:00:00.000000Z', '2026-11-21T16:00:00.000000Z',
                          '2026-11-22T00:00:00.000000Z'))
        self.assertEqual(self.due(), [])
        self.assertEqual(cron({}), '0 */4 * * *')
        self.assertIsNone(cron({'QORQUT_WATCHER_AT': 'off'}))
        with self.assertLogs('qorqut.watcher.runs', 'WARNING'):
            self.assertIsNone(cron({'QORQUT_WATCHER_AT': 'each hour'}))

    def test_a_waiting_run_moves_to_the_next_slot_instead_of_piling_up(self):
        first, = self.due()                    # 03:00:30: the 00:00 slot
        self.now += timedelta(minutes=30)
        self.assertEqual(self.due(), [], 'no new slot within the 4 hours')
        self.now += timedelta(minutes=30)        # 04:00:30: the 04:00 slot
        self.assertEqual(self.due(), [first])
        run, = self.runs_of()
        self.assertEqual((run['id'], run['state'], run['slot'], run['window_start'], run['window_end']),
                         (first, 'queued', '2026-11-22T04:00:00.000000Z', '2026-11-21T20:00:00.000000Z',
                          '2026-11-22T04:00:00.000000Z'))
        # A day later it is still one run, and its window is still the 8 hours before its slot.
        self.now += timedelta(days=1)
        self.due()
        run, = self.runs_of()
        self.assertEqual((run['window_start'], run['window_end']), ('2026-11-22T20:00:00.000000Z', '2026-11-23T04:00:00.000000Z'))
        self.assertEqual(len(self.runs_of()), 1)

    def test_the_window_is_the_eight_hours_before_the_slot_whatever_ran_before(self):
        self.run_row(state='done', window_start='2026-11-21T15:30:00.000000Z', window_end='2026-11-21T23:30:00.000000Z',
                     slot='2026-11-21T20:00:00.000000Z')
        queued, = self.due()
        self.assertEqual((self.row(queued)['window_start'], self.row(queued)['window_end']),
                         ('2026-11-21T16:00:00.000000Z', '2026-11-22T00:00:00.000000Z'))

    def test_the_kickoff_names_the_run_and_asks_for_the_two_calls(self):
        self.assertEqual(kickoff({'id': 'run-1'}),
                         '<qorqut-workflow>\nScheduled workflow: watch.\nRun: run-1\n'
                         'This is a fresh conversation started for this run alone. Call watcher_run_get, then do the work in '
                         'your brief, then call watcher_report_send once. Nobody is waiting for a reply.\n</qorqut-workflow>')

    def test_a_waiting_run_starts_in_a_fresh_conversation_with_its_kickoff(self):
        run, = self.due()
        self.tick += 100
        self.watcher_runs.step()          # marks it running and opens the fresh conversation
        self.tick += 100
        self.watcher_runs.step()          # records the conversation
        opened, = self.opener.opened
        self.assertEqual((opened['closing'], opened['key'], opened['text']), ('', f'watcher:{run}:1', kickoff({'id': run})))
        row = self.row(run)
        self.assertEqual((row['state'], row['agent_id'], row['conversation_id'], row['attempts']),
                         ('running', self.watcher.principal_id, 'conversation-1', 1))

    # ----- the read --------------------------------------------------------------------------------------------------

    def test_watcher_run_get_returns_the_period_now_and_who_ordubashy_is_and_nothing_of_earlier_runs(self):
        run_id = self.run_row(window_start='2026-11-22T02:00:00.000000Z', window_end='2026-11-22T03:00:00.000000Z')
        earlier = self.run_row(state='done', window_start='2026-11-22T01:00:00.000000Z', window_end='2026-11-22T01:30:00.000000Z')
        with self.runtime.database.transaction() as uow:
            uow.repository('watcher_items').insert({
                'id': new_id(), 'run_id': earlier, 'position': 1, 'kind': 'stalled_work', 'text': 'The Task went quiet.',
                'evidence': 'task:abc', 'created_at': at(self.now - timedelta(hours=2))})
        shown = self.read(run_id)
        self.assertEqual(shown['period'], {'start': '2026-11-22T02:00:00.000000Z', 'end': '2026-11-22T03:00:00.000000Z'})
        self.assertEqual(shown['now'], '2026-11-22T03:00:30.000000Z')
        self.assertEqual(shown['ordubashy'], {'agent_id': self.lead, 'name': 'Ordubashy'})
        self.assertEqual(set(shown), {'run_id', 'state', 'period', 'now', 'ordubashy'})
        for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker):
            with self.assertRaises(DomainError) as refusal:
                self.read(run_id, ctx=ctx)
            self.assertEqual(refusal.exception.code, 'forbidden')

    # ----- the report ------------------------------------------------------------------------------------------------

    def test_a_report_with_items_is_one_message_to_ordubashy_and_finishes_the_run(self):
        run_id = self.run_row()
        items = [self.item(), self.item('A Task has had no step for a day.', kind='stalled_work',
                                        evidence='task:abc "Renew the domain."')]
        sent = self.report(run_id, items)
        run = self.row(run_id)
        self.assertEqual((sent['items'], run['state']), (2, 'done'))
        self.assertEqual(run['result_json']['summary'], 'One watch.')
        self.assertEqual((run['result_json']['item_count'], run['result_json']['message_id']), (2, sent['message_id']))
        self.assertEqual([(row['position'], row['kind'], row['text']) for row in self.items(run_id)],
                         [(1, 'unrecorded_ask', 'The owner asked for the invoice.'),
                          (2, 'stalled_work', 'A Task has had no step for a day.')])
        message, = self.messages()
        self.assertEqual((message['id'], message['sender_id'], message['recipient_id'], message['project_id']),
                         (sent['message_id'], self.watcher.principal_id, self.lead, None))
        self.assertEqual(message['body'], NOTE + '\n\n'
                         '1. [Ask with no record] The owner asked for the invoice.\n'
                         '    Evidence: owner: "Send the invoice."\n'
                         '2. [Stalled work] A Task has had no step for a day.\n'
                         '    Evidence: task:abc "Renew the domain."')
        self.assertEqual(run['result_json']['body'], message['body'], 'the run keeps the body as sent, for the log')
        self.assertTrue(message['body'].startswith(NOTE + '\n\n1. [Ask with no record] '))
        with self.runtime.database.read() as uow:
            event = uow.connection.execute('SELECT * FROM inbox_events WHERE id=?', (message['event_id'],)).fetchone()
            delivery = uow.connection.execute('SELECT * FROM inbox_deliveries WHERE event_id=?', (message['event_id'],)).fetchall()
        self.assertEqual((event['source_type'], event['source_id'], event['actor_id']), ('agent_messages', sent['message_id'],
                                                                                        self.watcher.principal_id))
        self.assertEqual([(row['agent_id'], row['acknowledged_at']) for row in delivery], [(self.lead, None)])
        # A second call for the same run is refused, and nothing more is written.
        with self.assertRaises(DomainError) as refusal:
            self.report(run_id, items)
        self.assertEqual(refusal.exception.code, 'invalid_transition')
        self.assertEqual(len(self.messages()), 1)

    def test_thirteen_items_are_refused_with_the_instruction_to_keep_the_twelve_that_matter_most(self):
        run_id = self.run_row()
        with self.assertRaises(DomainError) as refusal:
            self.report(run_id, [self.item(f'Item {number}.') for number in range(13)])
        self.assertEqual(refusal.exception.code, 'validation_error')
        self.assertIn('keep the 12 that matter most', refusal.exception.message)
        self.assertEqual((self.messages(), self.items(run_id), self.row(run_id)['state']), ([], [], 'running'))

    def test_a_report_with_no_items_sends_nothing_and_still_finishes_the_run(self):
        run_id = self.run_row()
        sent = self.report(run_id, [], summary='Nothing was dropped.')
        run = self.row(run_id)
        self.assertEqual((run['state'], run['result_json']),
                         ('done', {'summary': 'Nothing was dropped.', 'item_count': 0, 'message_id': None, 'body': None}))
        self.assertIsNone(sent['message_id'])
        self.assertEqual((self.messages(), self.items(run_id)), ([], []))

    def test_only_the_watcher_in_person_on_its_own_running_run_may_report(self):
        run_id = self.run_row()
        for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker):
            with self.assertRaises(DomainError) as refusal:
                self.report(run_id, [self.item()], ctx=ctx)
            self.assertEqual(refusal.exception.code, 'forbidden')
        delegated = replace(self.watcher, delegation_binding_id=new_id(), delegation_assignment_id=new_id(),
                            delegation_generation=1)
        with self.assertRaises(DomainError) as refusal:
            self.report(run_id, [self.item()], ctx=delegated)
        self.assertEqual(refusal.exception.code, 'forbidden')
        # A running run of another agent is not the Watcher's.
        other = self.run_row(agent_id=self.lead, window_start=at(self.now - timedelta(hours=2)),
                             window_end=at(self.now - timedelta(hours=1)))
        with self.assertRaises(DomainError) as refusal:
            self.report(other, [self.item()])
        self.assertEqual(refusal.exception.code, 'forbidden')
        # Fallen out of running: the report has been sent already.
        with self.runtime.database.transaction() as uow:
            uow.repository('watcher_runs').update(run_id, {'state': 'done'})
        with self.assertRaises(DomainError) as refusal:
            self.report(run_id, [self.item()])
        self.assertEqual(refusal.exception.code, 'invalid_transition')
        self.assertEqual(self.messages(), [])

    def test_the_report_body_puts_the_note_first_and_numbers_the_items_with_their_evidence(self):
        body = report_body([self.item(), self.item('Someone waits.', kind='someone_waiting', evidence='agent: worker-2')])
        self.assertTrue(body.startswith(NOTE + '\n\n'))
        self.assertEqual(body.split('\n\n', 1)[1].split('\n')[0], '1. [Ask with no record] The owner asked for the invoice.')
        self.assertIn('2. [Someone waiting] Someone waits.\n    Evidence: agent: worker-2', body)


if __name__ == '__main__':
    unittest.main()