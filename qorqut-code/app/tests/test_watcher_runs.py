"""The Watcher's runs every 4 hours: when a run is due, the window it reads, and the one report it sends Ordubashy."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain
from qorqut_operations.records import public_ids

from qorqut import account_state
from qorqut.intake_contracts import CompactReceipt, WatcherOpening
from qorqut.native_chat.opener import SessionOpener
from qorqut.signoffs.ports import HostInputSources

from qorqut.watcher.asks import check_receipt
from qorqut.watcher.operations import Watcher, report_body
from qorqut.watcher.runs import Runs, cron
from qorqut.watcher.schema import NOTE
from qorqut.watcher.window import window_receipt

from test_experience import ExperienceCase

NOW = datetime(2026, 11, 22, 3, 0, 30, tzinfo=timezone.utc)


def opening_of(text):
    """The opening a kickoff message carries, held to the contract."""
    line, = [line for line in text.splitlines() if line.startswith('{"run_id"')]
    return WatcherOpening.model_validate(json.loads(line))


def at(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


class WatcherCase(ExperienceCase):
    """The watcher's tools and queue on the private-thread test runtime, with the Watcher added."""

    def setUp(self):
        super().setUp()
        self.now = NOW
        # As on the host: a report's stalled Task is judged with the Signoffs linked to it.
        self.runtime.signoffs.ports = replace(self.runtime.signoffs.ports, sources=HostInputSources())
        self.watcher = self.agent('watcher', 'Watcher')
        # The host's message tools are not part of this fixture: an agent's message is read where this one is allowed.
        self.runtime.application.registry.register(OperationDescriptor(
            'agents_messages_list', schema({'scope': {'enum': ['project', 'global']}}),
            scope_kinds=frozenset({'project', 'global'}), global_capability='read_global_context', effect_kind='read',
            supports_signoff=False, resolve_namespace=lambda ctx, args: 'global', read=lambda *a: {'items': []}))
        contexts = {ctx.principal_id: ctx for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker,
                                                      self.applier, self.watcher)}
        self.runtime.application.policy.context_for = lambda agent, **_: contexts[agent]
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE principals SET display_name='Ordubashy' WHERE id=?", (self.lead,))
        self.watcher_runs = Runs(self.runtime, clock=lambda: self.now, monotonic=lambda: self.tick,
                                 spawn=lambda target, *args: target(*args), environ={}, zone='UTC')
        self.watcher_ops = Watcher(self.runtime, clock=lambda: self.now, runs=self.watcher_runs).register()
        # The real answer to "is the owner's message on its way", over the fake hosts.
        self.real_opener = SessionOpener(self.runtime, managed_of=lambda: self.opener, probe=None, registry=None, locks=None,
                                         wake=None, adopt=None, limits=lambda: (45.0, 0.0, 600.0), clock=lambda: self.tick)
        self.opener.owner_on_the_way = self.real_opener.owner_on_the_way
        account_state.reset_for_tests()
        self.addCleanup(account_state.reset_for_tests)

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

    def item(self, text='The owner asked for the invoice.', kind='unrecorded_ask', evidence='owner: "Send the invoice."',
             record=None):
        """One report item. An ask with no ``record`` given is a request the running run has checked."""
        item = {'kind': kind, 'text': text, 'evidence': evidence, **({'record': record} if record else {})}
        if record is None and kind == 'unrecorded_ask':
            item.update(record='a' * 32, check_receipt=self.checked('a' * 32))
        return item

    def checked(self, event_id):
        """What ``watcher_ask_check`` returns to the Watcher's running run for this id."""
        with self.runtime.database.read() as uow:
            found = uow.connection.execute("SELECT id FROM watcher_runs WHERE state='running' AND agent_id=?",
                                           (self.watcher.principal_id,)).fetchone()
        return check_receipt(found, event_id) if found else 'none'

    def quiet_task(self):
        """A Task whose 24th hour without a change falls inside the window of ``run_row``."""
        identity, changed = new_id(), at(self.now - timedelta(hours=24, minutes=30))
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                'INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) '
                "VALUES(NULL,?,'Renew the domain.','open',?,?,?)", (identity, self.lead, changed, changed))
        return identity

    def question(self):
        """A message of an agent to Ordubashy, three hours old and not answered."""
        identity, sent = new_id(), at(self.now - timedelta(hours=3))
        with self.runtime.database.transaction() as uow:
            event = uow.connection.execute(
                'INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,created_at) '
                "VALUES(NULL,'agent_messages',?,?,'direct_message','Which one?',?)",
                (identity, self.worker, sent)).lastrowid
            uow.connection.execute(
                'INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,created_at,'
                "current_sender_id,current_recipient_id) VALUES(?,?,NULL,?,?,NULL,?,'Which one?',?,?,?)",
                (identity, event, self.worker, self.lead, identity, sent, self.worker, self.lead))
        return identity

    def receipt(self):
        """What the last page of the Watcher's running run returns; with no running run there is nothing to have read."""
        with self.runtime.database.read() as uow:
            found = uow.connection.execute("SELECT id FROM watcher_runs WHERE state='running' AND agent_id=?",
                                           (self.watcher.principal_id,)).fetchone()
            return window_receipt(uow.repository('watcher_runs').get(found['id'])) if found else 'none'

    def report(self, items, summary='One watch.', ctx=None):
        arguments = {'items': items, 'summary': summary, 'window_receipt': self.receipt()}
        with self.runtime.database.transaction() as uow:
            plan = self.watcher_ops.report_prepare(ctx or self.watcher, arguments, None, uow)
            return self.watcher_ops.report_apply(ctx or self.watcher, plan, uow)

    def send_report(self, key=None, **args):
        """The report as the Watcher's tool call, through the engine: its schema, receipts and replay check."""
        args.setdefault('window_receipt', self.receipt())
        return self.runtime.application.invoke(self.watcher, 'watcher_report_send', {'scope': 'global', **args},
                                               InvocationOptions(idempotency_key=key or new_id()))

    def key(self, run_id, attempt):
        return f'watcher:{run_id}:{self.row(run_id)["slot"]}:{attempt}'

    def public_id(self, identity):
        with self.runtime.database.read() as uow:
            return public_ids.registered(uow.connection, identity)

    def read(self, run_id, ctx=None):
        with self.runtime.database.read() as uow:
            args = {} if run_id is None else {'run_id': run_id}
            return self.watcher_ops.run_get(ctx or self.watcher, args, None, uow)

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

    def test_the_kickoff_carries_the_opening_with_the_public_run_id_and_the_report_call(self):
        run_id = self.run_row(window_start='2026-11-21T19:00:00.000000Z', window_end='2026-11-22T03:00:00.000000Z')
        text = self.watcher_runs.driver._sources[0].kickoff(self.row(run_id))
        opening = opening_of(text)
        self.assertEqual(opening.run_id, self.public_id(run_id))
        self.assertNotIn(run_id, text)
        self.assertEqual((opening.window.start, opening.window.end, opening.now),
                         ('2026-11-21T19:00:00.000000Z', '2026-11-22T03:00:00.000000Z', '2026-11-22T03:00:30.000000Z'))
        self.assertEqual((opening.ordubashy.agent_id, opening.ordubashy.name), (self.lead, 'Ordubashy'))
        self.assertIn('watcher_run_get', opening.reads)
        self.assertNotIn('watcher_report_send', opening.reads)
        self.assertTrue(text.startswith('<qorqut-workflow>\n') and text.endswith('\n</qorqut-workflow>'))
        for said in ('Nobody is waiting for a reply.', 'call watcher_report_send once', '"summary": "..."',
                     'Start with watcher_window_read with no cursor', '"window_receipt": "..."',
                     '"record": "..."', '"check_receipt": "..."', 'record is the id the item stands on',
                     'summary is always needed', 'Use a new idempotency_key', 'run_id is for logs only'):
            self.assertIn(said, text)
        self.assertNotIn('watcher_run_get, then', text)

    def test_a_waiting_run_starts_in_a_fresh_conversation_with_its_kickoff(self):
        run, = self.due()
        self.tick += 100
        self.watcher_runs.step()          # marks it running and opens the fresh conversation
        self.tick += 100
        self.watcher_runs.step()          # records the conversation
        opened, = self.opener.opened
        self.assertEqual((opened['closing'], opened['key']), ('', self.key(run, 1)))
        self.assertEqual(opening_of(opened['text']).run_id, self.public_id(run))
        row = self.row(run)
        self.assertEqual((row['state'], row['agent_id'], row['conversation_id'], row['attempts']),
                         ('running', self.watcher.principal_id, 'conversation-1', 1))

    # ----- after a finished run --------------------------------------------------------------------------------------

    def finished_run(self):
        """A run started in its conversation and then reported. Returns its id and the closes asked for."""
        closed = []

        def close(agent_id, mode):
            closed.append((agent_id, mode))
            self.opener.conversation = None

        self.opener.close = close
        run, = self.due()
        self.look(2)
        self.report([])
        return run, closed

    def look(self, times=1):
        for _ in range(times):
            self.tick += 200
            self.watcher_runs.step()

    def test_the_idle_conversation_of_a_done_run_is_closed_and_nothing_is_opened(self):
        _, closed = self.finished_run()
        self.watcher_runs = Runs(self.runtime, clock=lambda: self.now, monotonic=lambda: self.tick)     # after a restart
        self.look(3)
        self.assertEqual(closed, [(self.watcher.principal_id, 'graceful')])
        self.assertEqual(len(self.opener.opened), 1)

    def owner_message(self, conversation):
        """An owner's Chat message admitted for the Watcher's open session and not typed yet. Returns its id."""
        session, identity, now = new_id(), new_id(), at(self.now)
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                'INSERT INTO native_sessions(id,agent_id,provider,conversation_id,generation,transport,process_pid,'
                'process_started,observed_at,verified_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (session, self.watcher.principal_id, 'claude', conversation, 1, 'managed', 1, '1', now, now))
            uow.connection.execute(
                'INSERT INTO native_inputs(id,agent_id,session_id,origin,input_type,source_key,request_hash,principal_id,body,'
                'state,sequence,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (identity, self.watcher.principal_id, session, 'owner', 'chat', 'chat:one', '0' * 64, self.owner, 'Why?',
                 'waiting', 1, now, now))
        return identity

    def test_an_owner_message_not_taken_up_yet_keeps_the_session_which_closes_after_its_turn(self):
        _, closed = self.finished_run()
        message = self.owner_message('conversation-1')
        for state in ('waiting', 'submitting'):
            with self.runtime.database.transaction() as uow:
                uow.connection.execute('UPDATE native_inputs SET state=? WHERE id=?', (state, message))
            self.look(2)
            self.assertEqual(closed, [], state)
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE native_inputs SET state='submitted',body=NULL WHERE id=?", (message,))
        self.opener.phase = 'working'
        self.look()
        self.assertEqual(closed, [])
        self.opener.phase = 'idle'
        self.look()
        self.assertEqual(closed, [(self.watcher.principal_id, 'graceful')])

    def test_an_owner_open_and_an_open_in_progress_keep_the_session(self):
        _, closed = self.finished_run()
        agent_id = self.watcher.principal_id
        flight = self.real_opener._lock(agent_id)
        with flight:
            self.look()
        self.assertEqual(closed, [])
        self.real_opener._opens[agent_id] = ('chat-key', self.tick + 600)
        self.look(2)                                  # 400 seconds: the record has not expired
        self.assertEqual(closed, [])
        self.look()
        self.assertEqual(closed, [(agent_id, 'graceful')])
        self.assertFalse(flight.locked())

    def test_a_turn_that_runs_is_left_alone_until_it_is_idle(self):
        _, closed = self.finished_run()
        self.opener.phase = 'working'
        self.look(3)
        self.assertEqual(closed, [])
        self.opener.phase = 'idle'
        self.look()
        self.assertEqual(closed, [(self.watcher.principal_id, 'graceful')])

    def test_a_conversation_that_is_not_the_done_runs_is_not_closed(self):
        _, closed = self.finished_run()
        self.opener.conversation = 'the-owners-own'
        self.look(3)
        self.assertEqual(closed, [])

    def test_the_next_run_starts_in_a_fresh_conversation_after_the_close(self):
        self.finished_run()
        self.look()
        self.now += timedelta(hours=4)
        run, = self.due()
        self.look(2)
        opened = self.opener.opened[-1]
        self.assertEqual((opened['closing'], opened['key']), ('', self.key(run, 1)))
        self.assertEqual(self.row(run)['conversation_id'], 'conversation-2')

    def test_a_close_that_fails_is_tried_again_up_to_the_attempt_limit(self):
        self.finished_run()
        asked = []

        def fail(agent_id, mode):
            asked.append(agent_id)
            raise DomainError('host_unverified', 'The session did not answer')

        self.opener.close = fail
        self.look(5)
        self.assertEqual(len(asked), 3)

    def test_a_report_sent_before_the_conversation_was_recorded_still_closes_it(self):
        closed = []
        self.opener.close = lambda agent_id, mode: closed.append(agent_id)
        run, = self.due()
        self.look()                          # started; its conversation is recorded on the next pass
        self.report([])
        self.look(2)
        self.assertEqual((self.row(run)['conversation_id'], closed[:1]), ('conversation-1', [self.watcher.principal_id]))

    # ----- a full conversation ---------------------------------------------------------------------------------------

    def hosted_run(self):
        """A run running in its conversation. Returns its id, what the host adds to its status (filled by the test) and the
        closes asked for; a close ends the session."""
        closed, extra = [], {}

        def close(agent_id, mode):
            closed.append((agent_id, mode))
            self.opener.conversation = None

        def handle(agent_id):
            if self.opener.conversation is None:
                return None
            status = {'status': 'ok', 'state': 'ready', 'phase': self.opener.phase, 'session_id': self.opener.conversation,
                      **extra}
            return NS(client=NS(status=lambda: status))

        self.opener.close, self.opener.handle = close, handle
        run, = self.due()
        self.look(2)
        return run, extra, closed

    def filling_run(self):
        """A hosted run in the middle of a turn that has filled its conversation."""
        run, extra, closed = self.hosted_run()
        self.opener.phase = 'working'
        extra.update(usage={'tokens': 410_000, 'window': 1_000_000})
        return run, extra, closed

    def test_a_running_watch_over_the_limit_is_closed_mid_turn_and_started_again_in_a_fresh_conversation(self):
        run, host, closed = self.filling_run()
        self.look()                                          # the close is asked
        self.assertEqual((closed, self.row(run)['state']), ([(self.watcher.principal_id, 'graceful')], 'running'))
        host.clear()
        self.opener.phase = 'idle'
        self.now += timedelta(minutes=5)
        self.look(3)                                         # waiting, started, recorded
        first, second = self.opener.opened
        self.assertEqual((second['closing'], second['key']), ('', self.key(run, 2)))
        before, after = opening_of(first['text']), opening_of(second['text'])
        self.assertEqual((after.run_id, after.window, after.reads), (before.run_id, before.window, before.reads))
        row = self.row(run)
        self.assertEqual((row['state'], row['attempts'], row['conversation_id']), ('running', 2, 'conversation-2'))

    def test_a_second_full_conversation_abandons_the_watch_and_opens_nothing(self):
        run, _, closed = self.filling_run()
        self.look(4)                                         # closed, waiting, started again, recorded
        self.assertEqual(self.row(run)['conversation_id'], 'conversation-2')
        self.look(4)                                         # the fresh one is full too
        row = self.row(run)
        self.assertEqual((row['state'], row['result_json']),
                         ('abandoned', {'reason': 'The conversation reached its context limit before the run was finished'}))
        self.assertEqual((len(closed), len(self.opener.opened), self.opener.conversation), (2, 2, None))

    def test_a_watch_reported_while_its_full_conversation_closes_stays_done(self):
        run, _, closed = self.filling_run()
        self.look()                                          # the close is asked
        self.report([])                                      # the report was already on its way
        self.look(4)
        self.assertEqual((self.row(run)['state'], self.row(run)['attempts'], len(self.opener.opened), len(closed)),
                         ('done', 1, 1, 1))

    # ----- a lost conversation ---------------------------------------------------------------------------------------

    def test_a_watch_that_lost_its_conversation_starts_once_more_and_reports_once(self):
        run, = self.due()
        self.look(2)
        self.opener.conversation = None                      # gone before the report
        self.now += timedelta(minutes=21)
        self.look(3)                                         # waiting, started, recorded
        self.assertEqual([opened['key'] for opened in self.opener.opened], [self.key(run, 1), self.key(run, 2)])
        self.report([self.item()])
        row = self.row(run)
        self.assertEqual((row['state'], row['attempts'], len(self.messages()), len(self.runs_of())), ('done', 2, 1, 1))

    # ----- a run that stopped working --------------------------------------------------------------------------------

    def test_a_watch_stopped_by_a_usage_limit_waits_it_out_and_starts_on_the_newest_window(self):
        self.opener.client_for = lambda profile: 'claude'
        run, host, closed = self.hosted_run()
        first_key = self.key(run, 1)
        ended, resets = at(self.now), at(self.now + timedelta(hours=4, minutes=30))
        host.update(last_turn={'status': 'error', 'error_kind': 'usage_limit', 'resets_at': resets, 'finished_at': ended})
        account_state.observe_turn('claude', 'usage_limit', resets, None, ended, 'error')     # as the managed runtime does
        self.look()                                          # at once, with no idle time to wait out
        self.assertEqual(closed, [(self.watcher.principal_id, 'graceful')])
        host.clear()
        self.look(3)
        self.assertEqual((self.row(run)['state'], len(self.opener.opened)), ('queued', 1))
        self.now += timedelta(hours=4)                        # the next slot, still limited
        self.assertEqual(self.due(), [run])
        self.look(3)
        self.assertEqual((self.row(run)['state'], self.row(run)['attempts'], len(self.opener.opened)), ('queued', 0, 1))
        self.now += timedelta(minutes=31)                     # the limit is over
        self.look(2)
        row, second = self.row(run), self.opener.opened[1]
        self.assertEqual((row['state'], row['attempts'], row['slot']), ('running', 1, '2026-11-22T04:00:00.000000Z'))
        self.assertEqual(opening_of(second['text']).window.end, '2026-11-22T04:00:00.000000Z')
        self.assertEqual(second['key'], self.key(run, 1))
        self.assertNotEqual(second['key'], first_key)

    def test_an_idle_watch_is_started_again_then_abandoned_and_the_next_slot_runs(self):
        run, _, closed = self.hosted_run()
        self.now += timedelta(minutes=9)
        self.look(2)
        self.assertEqual(closed, [])
        self.now += timedelta(minutes=2)                      # 11 minutes: in a turn, then the owner writing to it
        self.opener.phase = 'working'
        self.look(2)
        self.opener.phase = 'idle'
        message = self.owner_message('conversation-1')
        self.look(2)
        self.assertEqual(closed, [])
        for change in ("state='submitting'", "state='submitted',body=NULL"):    # typed
            with self.runtime.database.transaction() as uow:
                uow.connection.execute(f'UPDATE native_inputs SET {change} WHERE id=?', (message,))
        self.look(4)                                          # closed, waiting, started again, recorded
        self.assertEqual((len(closed), self.row(run)['attempts'], self.row(run)['conversation_id']), (1, 2, 'conversation-2'))
        self.now += timedelta(minutes=11)
        self.look(2)
        self.assertEqual((self.row(run)['state'], self.row(run)['result_json']),
                         ('abandoned', {'reason': 'The conversation went idle before the run was finished'}))
        self.now += timedelta(hours=4)
        later, = self.due()
        self.look(2)
        self.assertEqual((self.row(later)['state'], self.row(later)['conversation_id']), ('running', 'conversation-3'))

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

    def test_watcher_run_get_with_no_run_id_returns_the_running_run(self):
        self.run_row(state='done', window_end='2026-11-21T23:00:00.000000Z')
        run_id = self.run_row()
        self.assertEqual(self.read(None)['run_id'], run_id)

    def test_watcher_run_get_accepts_the_public_id_the_opening_carries(self):
        run_id = self.run_row()
        opening = opening_of(self.watcher_runs.driver._sources[0].kickoff(self.row(run_id)))
        self.assertEqual(self.read(opening.run_id)['run_id'], run_id)

    def test_watcher_run_get_accepts_the_internal_id(self):
        run_id = self.run_row()
        self.watcher_runs.opening(self.row(run_id))                       # a run that also has a public name
        self.assertEqual(self.read(run_id)['run_id'], run_id)

    def test_watcher_run_get_with_no_run_id_and_no_running_run_is_refused(self):
        self.run_row(state='done')
        with self.assertRaises(DomainError) as refusal:
            self.read(None)
        self.assertEqual((refusal.exception.code, refusal.exception.message),
                         ('not_found', 'You have no running watch run. Name a run with run_id.'))

    # ----- the report ------------------------------------------------------------------------------------------------

    def test_a_report_with_items_is_one_message_to_ordubashy_and_finishes_the_run(self):
        run_id = self.run_row()
        items = [self.item(), self.item('A Task has had no step for a day.', kind='stalled_work',
                                        evidence='task:abc "Renew the domain."', record=self.quiet_task())]
        self.report(items)
        run = self.row(run_id)
        self.assertEqual(run['state'], 'done')
        self.assertEqual(run['result_json']['summary'], 'One watch.')
        self.assertEqual(run['result_json']['item_count'], 2)
        self.assertEqual(run['result_json']['records'], [item['record'] for item in items])
        self.assertEqual([(row['position'], row['kind'], row['text']) for row in self.items(run_id)],
                         [(1, 'unrecorded_ask', 'The owner asked for the invoice.'),
                          (2, 'stalled_work', 'A Task has had no step for a day.')])
        message, = self.messages()
        self.assertEqual((message['id'], message['sender_id'], message['recipient_id'], message['project_id']),
                         (run['result_json']['message_id'], self.watcher.principal_id, self.lead, None))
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
        self.assertEqual((event['source_type'], event['source_id'], event['actor_id']), ('agent_messages', message['id'],
                                                                                        self.watcher.principal_id))
        self.assertEqual([(row['agent_id'], row['acknowledged_at']) for row in delivery], [(self.lead, None)])
        # A second call for the same run is refused, and nothing more is written.
        with self.assertRaises(DomainError) as refusal:
            self.report(items)
        self.assertEqual(refusal.exception.code, 'invalid_transition')
        self.assertIn('You have no running watch run', refusal.exception.message)
        self.assertEqual(len(self.messages()), 1)

    def test_thirteen_items_are_refused_with_the_instruction_to_keep_the_twelve_that_matter_most(self):
        run_id = self.run_row()
        with self.assertRaises(DomainError) as refusal:
            self.report([self.item(f'Item {number}.') for number in range(13)])
        self.assertEqual(refusal.exception.code, 'validation_error')
        self.assertIn('keep the 12 that matter most', refusal.exception.message)
        self.assertEqual((self.messages(), self.items(run_id), self.row(run_id)['state']), ([], [], 'running'))

    def test_a_report_with_no_items_sends_nothing_and_still_finishes_the_run(self):
        run_id = self.run_row()
        sent = self.report([], summary='Nothing was dropped.')
        run = self.row(run_id)
        self.assertEqual((run['state'], run['result_json']),
                         ('done', {'summary': 'Nothing was dropped.', 'item_count': 0, 'message_id': None, 'body': None,
                                   'records': []}))
        self.assertEqual((sent['saved'], sent['event_state'], sent['run_state']), ([], 'handled', 'done'))
        self.assertEqual((self.messages(), self.items(run_id)), ([], []))

    def test_only_the_watcher_in_person_on_its_own_running_run_may_report(self):
        run_id = self.run_row()
        for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker):
            with self.assertRaises(DomainError) as refusal:
                self.report([self.item()], ctx=ctx)
            self.assertEqual(refusal.exception.code, 'forbidden')
        self.assertEqual(self.row(run_id)['state'], 'running')

    def test_a_report_with_no_run_id_completes_the_callers_own_running_run(self):
        other = self.run_row(agent_id=self.lead, slot=at(self.now - timedelta(hours=4)))
        run_id = self.run_row()
        reported = self.send_report(summary='Nothing was dropped.')
        self.assertEqual(reported.status, 'ok', reported.error and plain(reported.error))
        self.assertEqual((self.row(run_id)['state'], self.row(other)['state']), ('done', 'running'))

    def test_the_report_answers_with_the_shared_receipt(self):
        self.run_row(window_start=at(self.now - timedelta(hours=8)))
        question = self.question()
        waiting = {**self.item(kind='someone_waiting', record=question), 'check_receipt': self.checked(question)}
        reported = self.send_report(items=[self.item(), waiting], summary='One watch.')
        receipt = plain(reported.data)
        self.assertEqual(receipt, {
            'schema_version': 2, 'saved': [{'clause': 'c1', 'kind': 'unrecorded_ask'}, {'clause': 'c2', 'kind': 'someone_waiting'}],
            'remaining': [], 'missing': [], 'conflicts': [], 'event_state': 'handled', 'run_state': 'done'})
        CompactReceipt.model_validate(receipt)

    def test_a_report_that_sends_a_run_id_is_refused_with_the_exact_call_and_saves_nothing(self):
        run_id = self.run_row()
        refused = self.send_report(run_id=run_id, items=[self.item()], summary='One watch.')
        self.assertEqual((refused.status, refused.error['code']), ('error', 'validation_error'))
        for said in ('items (0 to 12 objects with kind, text, evidence and record)', 'summary', 'with no run_id'):
            self.assertIn(said, refused.error['message'])
        self.assertEqual((self.row(run_id)['state'], self.items(run_id), self.messages()), ('running', [], []))

    def test_a_report_with_no_running_run_is_refused(self):
        queued = self.run_row(state='queued', slot=at(self.now - timedelta(hours=4)))
        other = self.run_row(agent_id=self.lead)
        refused = self.send_report(items=[self.item()], summary='One watch.')
        self.assertEqual((refused.status, refused.error['code']), ('error', 'invalid_transition'))
        self.assertIn('You have no running watch run', refused.error['message'])
        self.assertEqual((self.row(queued)['state'], self.row(other)['state'], self.messages()), ('queued', 'running', []))

    def test_a_run_that_stopped_running_between_prepare_and_apply_is_refused(self):
        run_id = self.run_row()
        with self.runtime.database.transaction() as uow:
            plan = self.watcher_ops.report_prepare(
                self.watcher, {'items': [self.item()], 'summary': 'One watch.', 'window_receipt': self.receipt()}, None, uow)
        with self.runtime.database.transaction() as uow:
            uow.repository('watcher_runs').update(run_id, {'state': 'abandoned'})
        for replacement in (False, True):
            if replacement:
                later = self.run_row(slot=at(self.now + timedelta(hours=4)))
            with self.assertRaises(DomainError) as refusal:
                with self.runtime.database.transaction() as uow:
                    self.watcher_ops.report_apply(self.watcher, plan, uow)
            self.assertEqual(refusal.exception.code, 'invalid_transition')
        self.assertEqual((self.row(later)['state'], self.messages(), self.items(run_id), self.items(later)),
                         ('running', [], [], []))

    def test_a_report_without_a_summary_is_refused_and_nothing_is_saved(self):
        run_id = self.run_row()
        refused = self.send_report(items=[self.item()])
        self.assertEqual((refused.status, refused.error['code']), ('error', 'validation_error'))
        self.assertEqual((self.row(run_id)['state'], self.row(run_id)['result_json'], self.items(run_id), self.messages()),
                         ('running', None, [], []))

    def test_an_earlier_watchs_key_is_refused_and_a_new_key_completes_the_later_run(self):
        self.run_row(slot=at(self.now - timedelta(hours=4)))
        report = {'items': [self.item()], 'summary': 'One watch.'}
        earlier = {**report, 'window_receipt': self.receipt()}
        self.assertEqual(self.send_report('watch-report', **earlier).status, 'ok')
        later = self.run_row()
        refused = self.send_report('watch-report', **earlier)
        self.assertEqual((refused.status, refused.error['code']), ('error', 'idempotency_conflict'))
        self.assertIn('new idempotency_key', refused.error['message'])
        # With the later run's receipt it is other input under a used key, which the engine refuses first.
        refused = self.send_report('watch-report', **report)
        self.assertEqual((refused.status, refused.error['code']), ('error', 'idempotency_conflict'))
        self.assertEqual((self.row(later)['state'], len(self.messages())), ('running', 1))
        # The later run checks its requests itself.
        self.assertEqual(self.send_report('watch-report-2', **{**report, 'items': [self.item()]}).status, 'ok')
        self.assertEqual((self.row(later)['state'], len(self.messages())), ('done', 2))

    def test_a_retry_after_the_run_is_done_returns_the_saved_receipt_and_sends_nothing_more(self):
        run_id = self.run_row()
        report = {'items': [self.item()], 'summary': 'One watch.', 'window_receipt': self.receipt()}
        first = self.send_report('watch-report', **report)
        again = self.send_report('watch-report', **report)
        self.assertEqual((first.status, again.status), ('ok', 'ok'), again.error and plain(again.error))
        self.assertEqual(plain(again.data), plain(first.data))
        self.assertEqual((self.row(run_id)['state'], len(self.messages()), len(self.items(run_id))), ('done', 1, 1))

    def test_the_report_body_puts_the_note_first_and_numbers_the_items_with_their_evidence(self):
        body = report_body([self.item(), self.item('Someone waits.', kind='someone_waiting', evidence='agent: worker-2')])
        self.assertTrue(body.startswith(NOTE + '\n\n'))
        self.assertEqual(body.split('\n\n', 1)[1].split('\n')[0], '1. [Ask with no record] The owner asked for the invoice.')
        self.assertIn('2. [Someone waiting] Someone waits.\n    Evidence: agent: worker-2', body)


if __name__ == '__main__':
    unittest.main()