"""The driver that starts runs in a fresh conversation: any number of agents and sources, over a source and hosts that are fakes.
The Learning Applier's own use of it is in ``test_experience_runs.py``."""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.admission import RecoveryAdmission

from qorqut.native_chat.fresh_runs import FreshRuns, RunSource, stamp
from qorqut.native_chat.session_work import SessionWork

NOW = datetime(2026, 12, 1, 3, 0, 0, tzinfo=timezone.utc)
TAKE_UP = 'Take up your work.'


class Database:
    """The driver's database as it uses it: read and write units over one connection that only holds ``native_sessions``."""

    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.execute('CREATE TABLE native_sessions(agent_id TEXT, conversation_id TEXT, observed_at TEXT)')
        self.operations = []

    @contextmanager
    def read(self):
        yield NS(connection=self.connection)

    def observe(self, name):
        return nullcontext()

    @contextmanager
    def transaction(self, operation=None):
        self.operations.append(operation)
        yield NS(connection=self.connection)


class Hosts:
    """The session opener and its managed runtime for several agents, one conversation each, as the experience tests have for one."""

    def __init__(self):
        self.managed, self.conversations, self.phases, self.off = self, {}, {}, set()
        self.fail, self.opened, self.attempts, self.admission = {}, [], [], RecoveryAdmission()

    def handle(self, agent_id):
        conversation = self.conversations.get(agent_id)
        if conversation is None:
            return None
        return NS(client=NS(status=lambda: {'status': 'ok', 'state': 'ready', 'phase': self.phases.get(agent_id, 'idle'),
                                            'session_id': conversation}))

    def wakeable(self, agent_id):
        return agent_id not in self.off

    def admitted(self):
        return self.admission.writer()

    def replace(self, profile, closing, compose, key):
        agent_id = profile['agent_id']
        self.attempts.append(agent_id)
        if self.fail.get(agent_id):
            raise DomainError(self.fail[agent_id], 'The session did not open')
        self.opened.append({'agent': agent_id, 'closing': closing, 'text': compose(), 'key': key})
        self.conversations[agent_id] = f'conversation-{len(self.opened)}'
        return self.conversations[agent_id]

    def opened_for(self, agent_id):
        return [opened for opened in self.opened if opened['agent'] == agent_id]


class Source(RunSource):
    """Runs held in memory: ``waiting``, ``running``, ``done`` or ``abandoned``. A waiting run names the agent it is for."""

    label = 'Fake run'

    def __init__(self, name='fake', closes=None):
        self.name, self.operation = name, f'{name}.run'
        self.runs, self.refused, self.closes, self.asked = {}, set(), closes, []

    def add(self, run_id, agent_id):
        self.runs[run_id] = {'id': run_id, 'wanted': agent_id, 'state': 'waiting', 'agent_id': None, 'attempts': 0,
                             'conversation_id': None, 'started_at': None, 'seen_at': None, 'result': None, 'closed': False}
        return self.runs[run_id]

    def _of(self, state, agent_id):
        return [run for run in self.runs.values() if run['state'] == state and (run['wanted'] if state == 'waiting' else run['agent_id']) == agent_id]

    def agents(self, conn):
        found = []
        for run in self.runs.values():
            agent = run['wanted'] if run['state'] == 'waiting' else run['agent_id']
            if (run['state'] in ('waiting', 'running') or (self.closes and run['state'] == 'done' and not run['closed'])) \
                    and agent not in found:
                found.append(agent)
        return found

    def running(self, conn, agent_id):
        return dict(self._of('running', agent_id)[0]) if self._of('running', agent_id) else None

    def waiting(self, conn, agent_id):
        return dict(self._of('waiting', agent_id)[0]) if self._of('waiting', agent_id) else None

    def may_start(self, conn, run, agent_id):
        return run['id'] not in self.refused

    def mark_running(self, uow, run, agent_id, now):
        current = self.runs[run['id']]
        if current['state'] != 'waiting':
            return None
        current.update(state='running', agent_id=agent_id, conversation_id=None, attempts=current['attempts'] + 1,
                       started_at=now, seen_at=now)
        return dict(current)

    def _change(self, run, **values):
        current = self.runs[run['id']]
        if current['state'] != 'running':
            return False
        current.update(values)
        return True

    def mark_opened(self, uow, run, conversation_id, now):
        return self._change(run, conversation_id=conversation_id, seen_at=now)

    def mark_seen(self, uow, run, now):
        return self._change(run, seen_at=now)

    def mark_waiting(self, uow, run, *, clear_seen=False):
        return self._change(run, state='waiting', conversation_id=None, **({'seen_at': None} if clear_seen else {}))

    def mark_abandoned(self, uow, run, reason, code, now):
        return self._change(run, state='abandoned', finished_at=now, result={'reason': reason, **({'code': code} if code else {})})

    def kickoff(self, run):
        return f'Kickoff {run["id"]}'

    def key(self, run):
        return f'{self.name}:{run["id"]}:{run["attempts"]}'

    def after_finish(self, conn, agent_id):
        self.asked.append(agent_id)
        for run in self.runs.values():
            if self.closes and run['state'] == 'done' and not run['closed'] and run['agent_id'] == agent_id:
                return {'run': dict(run), 'text': TAKE_UP, 'key': f'{self.name}:after:{run["id"]}'}
        return None

    def mark_after_finish(self, uow, run, now):
        self.runs[run['id']]['closed'] = True
        return True

    def finish(self, run_id):
        self.runs[run_id]['state'] = 'done'


class DriverCase(unittest.TestCase):
    def setUp(self):
        self.now, self.tick = NOW, 0.0
        self.database, self.hosts = Database(), Hosts()
        self.runtime = NS(database=self.database, application=NS(ensure_writes_open=lambda uow: None),
                          native_chat=NS(opener=self.hosts), paths=None)
        self.driver = FreshRuns(self.runtime, clock=lambda: self.now, monotonic=lambda: self.tick,
                                spawn=lambda target, *args: target(*args))
        self.source = self.driver.register(Source())
        profile = patch('qorqut.native_chat.store.active_profile', lambda conn, agent, *a, **k: {'agent_id': agent})
        profile.start()
        self.addCleanup(profile.stop)
        self.addCleanup(self.database.connection.close)

    def pass_(self, seconds=100):
        """One look of the backend at the runs, later."""
        self.tick += seconds
        self.driver.step()

    def passes(self, count=2):
        for _ in range(count):
            self.pass_()

    def state(self, run_id, source=None):
        run = (source or self.source).runs[run_id]
        return run['state'], run['attempts'], run['conversation_id']

    def bound(self, agent_id, conversation, observed):
        self.database.connection.execute('INSERT INTO native_sessions VALUES(?,?,?)', (agent_id, conversation, stamp(observed)))


class StartTests(DriverCase):
    def test_two_agents_with_waiting_runs_both_start_at_the_same_time(self):
        self.source.add('r1', 'agent-a'), self.source.add('r2', 'agent-b')
        self.hosts.conversations['agent-a'] = 'yesterday'
        self.pass_()
        self.assertEqual(sorted(self.driver._flows), ['agent-a', 'agent-b'])      # both starts are in flight
        self.assertEqual((self.state('r1'), self.state('r2')), (('running', 1, None), ('running', 1, None)))
        self.pass_()
        self.assertEqual({opened['agent']: (opened['closing'], opened['text'], opened['key']) for opened in self.hosts.opened},
                         {'agent-a': ('yesterday', 'Kickoff r1', 'fake:r1:1'), 'agent-b': ('', 'Kickoff r2', 'fake:r2:1')})
        self.assertEqual((self.state('r1'), self.state('r2')),
                         (('running', 1, 'conversation-1'), ('running', 1, 'conversation-2')))
        self.assertEqual(self.driver._flows, {})
        self.assertIn('fake.run-start', self.database.operations)

    def test_a_waiting_run_does_not_start_while_its_source_says_no_and_starts_once_it_says_yes(self):
        self.source.add('r1', 'agent-a')
        self.source.refused.add('r1')
        self.passes(3)
        self.assertEqual((self.hosts.opened, self.state('r1')), ([], ('waiting', 0, None)))
        self.source.refused.clear()
        self.passes()
        self.assertEqual((len(self.hosts.opened), self.state('r1')), (1, ('running', 1, 'conversation-1')))

    def test_a_second_run_of_the_same_agent_waits_for_the_first(self):
        self.source.add('r1', 'agent-a'), self.source.add('r2', 'agent-a')
        self.passes(3)
        self.assertEqual((self.state('r1'), self.state('r2'), len(self.hosts.opened)),
                         (('running', 1, 'conversation-1'), ('waiting', 0, None), 1))
        self.source.finish('r1')
        self.passes()
        self.assertEqual((self.state('r2'), self.hosts.opened[1]['closing']), (('running', 1, 'conversation-2'), 'conversation-1'))

    def test_an_agent_in_the_middle_of_a_turn_or_switched_off_is_left_alone(self):
        self.source.add('r1', 'agent-a')
        self.hosts.conversations['agent-a'], self.hosts.phases['agent-a'] = 'yesterday', 'working'
        self.passes()
        self.assertEqual((self.hosts.opened, self.state('r1')[0]), ([], 'waiting'))
        self.hosts.phases['agent-a'] = 'idle'
        self.hosts.off.add('agent-a')
        self.passes()
        self.assertEqual((self.hosts.opened, self.state('r1')[0]), ([], 'waiting'))
        self.hosts.off.clear()
        self.passes()
        self.assertEqual((self.hosts.opened[0]['closing'], self.state('r1')[0]), ('yesterday', 'running'))

    def test_nothing_starts_without_a_managed_runtime_and_the_pass_is_paced_and_never_raises(self):
        self.source.add('r1', 'agent-a')
        self.hosts.managed = None
        self.passes()
        self.assertEqual(self.state('r1')[0], 'waiting')
        self.hosts.managed = self.hosts
        self.driver.step()                    # too soon after the last one
        self.assertEqual(self.state('r1')[0], 'waiting')
        self.source.agents = lambda conn: 1 / 0
        with self.assertLogs('qorqut.native_chat.fresh_runs', 'WARNING'):
            self.pass_()

    def test_an_agent_has_one_running_run_across_sources_and_the_first_registered_source_goes_first(self):
        other = self.driver.register(Source('other'))
        other.add('o1', 'agent-a'), self.source.add('r1', 'agent-a')
        self.passes(3)
        self.assertEqual((self.state('r1'), self.state('o1', other)), (('running', 1, 'conversation-1'), ('waiting', 0, None)))
        self.source.finish('r1')
        self.passes()
        self.assertEqual((self.state('o1', other), self.hosts.opened[1]['key']), (('running', 1, 'conversation-2'), 'other:o1:1'))
        with self.assertRaises(ValueError):
            self.driver.register(Source('other'))


    def test_a_run_is_not_started_in_a_conversation_the_owner_opened_meanwhile(self):
        self.source.add('r1', 'agent-a')
        replace = self.hosts.replace

        def owner_first(*args):
            self.hosts.conversations['agent-a'] = 'the-owners'       # resumed after the pass saw nobody running
            self.hosts.replace = replace
            return replace(*args)
        self.hosts.replace = owner_first
        self.pass_()
        self.driver.settle()
        self.assertEqual((self.hosts.opened, self.state('r1')), ([], ('waiting', 1, None)))
        self.passes()
        self.assertEqual([(opened['closing'], opened['text']) for opened in self.hosts.opened], [('the-owners', self.source.kickoff({'id': 'r1'}))])
        self.assertEqual(self.state('r1'), ('running', 2, 'conversation-1'))


class FailureTests(DriverCase):
    def test_a_start_that_fails_is_tried_again_and_given_up_after_three_for_that_agent_only(self):
        self.source.add('r1', 'agent-a')
        self.hosts.fail['agent-a'] = 'close_timeout'
        self.passes()
        self.assertEqual(self.state('r1'), ('waiting', 1, None))
        self.source.add('r2', 'agent-b')                 # another agent is not held back by agent-a's pause
        self.pass_(60)
        self.assertEqual((self.state('r1')[1], self.state('r2')), (1, ('running', 1, None)))
        self.pass_()
        self.assertEqual((self.state('r1'), self.state('r2')), (('running', 2, None), ('running', 1, 'conversation-1')))
        self.pass_()
        self.assertEqual(self.state('r1'), ('waiting', 2, None))
        self.pass_(130)
        self.pass_()
        self.assertEqual(self.state('r1')[:2], ('abandoned', 3))
        self.assertEqual(self.source.runs['r1']['result'], {'reason': 'A fresh conversation could not be started', 'code': 'close_timeout'})
        self.assertEqual(self.state('r2'), ('running', 1, 'conversation-1'))
        self.assertEqual(self.hosts.attempts.count('agent-a'), 3)

    def test_each_agent_has_its_own_limit_of_failed_starts(self):
        self.source.add('r1', 'agent-a'), self.source.add('r2', 'agent-b')
        self.hosts.fail.update({'agent-a': 'close_timeout', 'agent-b': 'not_replaced'})
        for _ in range(4):
            self.passes()
            self.pass_(130)
        self.assertEqual((self.state('r1')[:2], self.state('r2')[:2]), (('abandoned', 3), ('abandoned', 3)))
        self.assertEqual((self.source.runs['r1']['result']['code'], self.source.runs['r2']['result']['code']),
                         ('close_timeout', 'not_replaced'))

    def test_a_run_whose_conversation_is_gone_is_started_once_more_and_then_given_up(self):
        self.source.add('r1', 'agent-a')
        self.passes()
        self.assertEqual(self.state('r1'), ('running', 1, 'conversation-1'))
        self.hosts.conversations.pop('agent-a')                      # the session ended without the run being finished
        self.now += timedelta(minutes=5)
        self.pass_()
        self.assertEqual(self.state('r1')[0], 'running')
        self.now += timedelta(minutes=20)
        self.pass_()
        self.assertEqual((self.state('r1'), self.source.runs['r1']['seen_at']), (('waiting', 1, None), None))
        self.passes()
        self.assertEqual(self.state('r1'), ('running', 2, 'conversation-2'))
        self.hosts.conversations['agent-a'] = 'something-else'      # another conversation; the run's own is gone
        self.now += timedelta(minutes=21)
        self.pass_()
        self.assertEqual((self.state('r1')[0], self.source.runs['r1']['result']),
                         ('abandoned', {'reason': 'The conversation ended before the run was finished'}))

    def test_a_conversation_that_runs_is_seen_once_a_minute_and_stays_running_past_the_stall(self):
        self.source.add('r1', 'agent-a')
        self.passes()
        seen = []
        self.source.mark_seen = lambda uow, run, now: seen.append(now) or True
        self.now += timedelta(hours=2)
        self.pass_(30), self.pass_(30), self.pass_(30)
        self.assertEqual((self.state('r1')[0], len(seen)), ('running', 2))

    def test_a_run_started_but_never_recorded_adopts_the_conversation_that_began_after_it_or_starts_again(self):
        self.source.add('r1', 'agent-a')
        self.passes()
        self.driver._flows.clear()                       # the service stopped before the open reported back
        self.source.runs['r1']['conversation_id'] = None
        self.bound('agent-a', 'conversation-1', self.now + timedelta(seconds=5))
        self.pass_()
        self.assertEqual(self.state('r1'), ('running', 1, 'conversation-1'))
        # An older conversation never got the first message: the run is started again in a fresh one.
        self.source.add('r2', 'agent-b')
        self.hosts.conversations['agent-b'] = 'yesterday'
        self.source.runs['r2'].update(state='running', agent_id='agent-b', attempts=1, started_at=stamp(self.now), seen_at=stamp(self.now))
        self.bound('agent-b', 'yesterday', self.now - timedelta(hours=9))
        self.pass_()
        self.assertEqual(self.state('r2')[0], 'waiting')
        self.passes()
        self.assertEqual((self.hosts.opened_for('agent-b')[0]['closing'], self.state('r2')), ('yesterday', ('running', 2, 'conversation-2')))


class FinishedRunTests(DriverCase):
    def setUp(self):
        super().setUp()
        self.source.closes = True
        self.source.add('r1', 'agent-a')
        self.passes()
        self.source.finish('r1')

    def test_a_finished_run_closes_and_replaces_its_conversation_once_and_only_when_the_agent_is_idle(self):
        self.hosts.phases['agent-a'] = 'working'
        self.passes()
        self.assertEqual((len(self.hosts.opened), self.source.runs['r1']['closed']), (1, False))
        self.hosts.phases['agent-a'] = 'idle'
        self.pass_()
        opened = self.hosts.opened[1]
        self.assertEqual((opened['closing'], opened['text'], opened['key']), ('conversation-1', TAKE_UP, 'fake:after:r1'))
        self.assertFalse(self.source.runs['r1']['closed'])           # recorded once the open is seen to have worked
        self.passes(4)
        self.assertEqual((len(self.hosts.opened), self.source.runs['r1']['closed']), (2, True))
        self.assertEqual(self.hosts.conversations['agent-a'], 'conversation-2')

    def test_a_conversation_that_is_gone_or_is_another_one_is_recorded_and_nothing_is_opened(self):
        self.hosts.conversations['agent-a'] = 'something-else'
        self.pass_()
        self.assertEqual((len(self.hosts.opened), self.source.runs['r1']['closed']), (1, True))
        self.source.add('r2', 'agent-b')
        self.passes()
        self.source.finish('r2')
        self.hosts.conversations.pop('agent-b')
        self.hosts.off.add('agent-b')
        self.pass_()
        self.assertEqual((len(self.hosts.opened), self.source.runs['r2']['closed']), (2, True))

    def test_a_failed_replacement_is_tried_again_after_the_pause_up_to_three_times_and_then_recorded(self):
        self.hosts.fail['agent-a'] = 'close_timeout'      # the start of r1 was the first attempt of this agent
        self.pass_()
        self.assertEqual(self.hosts.attempts.count('agent-a'), 2)
        self.pass_()
        self.assertEqual(self.source.runs['r1']['closed'], False)
        self.pass_(60)                                   # too soon after a failure
        self.assertEqual(self.hosts.attempts.count('agent-a'), 2)
        for _ in range(3):
            self.pass_(130), self.pass_(130)             # an attempt, then its outcome
        self.assertEqual((self.hosts.attempts.count('agent-a'), self.source.runs['r1']['closed']), (4, True))
        self.passes(3)
        self.assertEqual(self.hosts.attempts.count('agent-a'), 4)        # given up: not named again

    def test_a_waiting_run_that_can_start_starts_instead_and_one_that_is_refused_does_not_hold_it_back(self):
        self.source.add('r2', 'agent-a')
        self.passes()
        self.assertEqual((self.state('r2'), self.hosts.opened[1]['text'], self.source.runs['r1']['closed']),
                         (('running', 1, 'conversation-2'), 'Kickoff r2', False))
        self.source.finish('r2')
        self.source.add('r3', 'agent-a')
        self.source.refused.add('r3')
        self.passes(3)
        self.assertEqual((self.hosts.opened[-1]['text'], self.state('r3')[0]), (TAKE_UP, 'waiting'))

    def test_a_source_that_does_not_ask_for_a_close_alone_keeps_its_close_and_replace(self):
        # The Learning Applier's source is one of these: nothing is closed without a fresh conversation in its place.
        self.hosts.close = lambda *a: self.fail('closed without a replacement')
        self.source.closes = False
        self.passes(3)
        self.assertEqual((len(self.hosts.opened), self.hosts.conversations['agent-a']), (1, 'conversation-1'))

    def test_nothing_is_asked_about_an_agent_with_a_running_run(self):
        self.source.add('r2', 'agent-a')
        self.source.runs['r2'].update(state='running', agent_id='agent-a', attempts=1, conversation_id='conversation-1',
                                      started_at=stamp(self.now), seen_at=stamp(self.now))
        self.source.asked.clear()
        self.passes()
        self.assertEqual((self.source.asked, len(self.hosts.opened)), ([], 1))



class HeldTests(DriverCase):
    """While new session work is held back (``session_work.py``), a start ends at its two early points and its run waits."""

    def setUp(self):
        super().setUp()
        self.work = self.runtime.native_chat.session_work = SessionWork()
        self.source.add('r1', 'agent-a')
        self.hosts.conversations['agent-a'] = 'yesterday'

    def hold_in(self, name):
        """Set the hold just before this method of the hosts does its work."""
        call = getattr(self.hosts, name)
        setattr(self.hosts, name, lambda *args: (self.work.hold('stop'), call(*args))[1])

    def test_a_start_is_cancelled_before_the_replacement_and_its_run_waits(self):
        self.driver._spawn = lambda target, *args: (self.work.hold('stop'), target(*args))
        self.pass_()
        self.driver.settle()
        self.assertEqual((self.hosts.attempts, self.state('r1')), ([], ('waiting', 1, None)))

    def test_a_start_is_cancelled_between_the_close_and_the_open(self):
        self.hold_in('replace')
        self.pass_()
        self.driver.settle()
        self.assertEqual((self.hosts.attempts, self.hosts.opened), (['agent-a'], []))
        self.assertEqual(self.state('r1'), ('waiting', 1, None))

    def test_a_cancelled_start_never_gives_its_run_up_and_is_not_paced(self):
        self.source.runs['r1']['attempts'] = self.source.start_attempts - 1
        self.hold_in('replace')
        self.pass_()
        self.driver.settle()
        self.assertEqual(self.state('r1'), ('waiting', self.source.start_attempts, None))
        self.assertEqual(self.driver._retry_at, {})

    def test_an_open_refused_because_writes_are_closed_is_no_failure_of_the_run(self):
        self.source.runs['r1']['attempts'] = self.source.start_attempts - 1
        self.hosts.fail['agent-a'] = 'maintenance'
        self.pass_()
        self.driver.settle()
        self.assertEqual(self.state('r1'), ('waiting', self.source.start_attempts, None))

    def test_a_run_waits_unmarked_while_writes_are_closed_and_starts_once_they_open(self):
        self.hosts.admission.close_and_wait(timeout=1)
        for _ in range(5):
            self.pass_()
        self.assertEqual((self.hosts.attempts, self.state('r1')), ([], ('waiting', 0, None)))
        self.hosts.admission.open()
        self.pass_()
        self.pass_()
        self.assertEqual((self.hosts.attempts, self.state('r1')), (['agent-a'], ('running', 1, 'conversation-1')))

    def test_the_replacement_after_a_finished_run_is_cancelled_only_before_its_close(self):
        source = self.driver.register(Source('closing', closes=True))
        source.add('r2', 'agent-b').update(state='done', agent_id='agent-b', conversation_id='finished')
        self.source.runs.clear()
        self.hosts.conversations['agent-b'] = 'finished'
        self.driver._spawn = lambda target, *args: (self.work.hold('stop'), target(*args))
        self.pass_()
        self.driver.settle()
        self.assertEqual((self.hosts.attempts, source.runs['r2']['closed'], self.driver._closings), ([], False, {}))
        self.work.release('stop')
        self.driver._spawn = lambda target, *args: target(*args)
        self.hold_in('replace')                                          # now the hold comes once the close may have begun
        self.pass_()
        self.driver.settle()
        self.assertEqual((len(self.hosts.opened_for('agent-b')), source.runs['r2']['closed']), (1, True))

    def test_settling_names_a_run_whose_start_has_not_ended_and_goes_on_past_a_refused_record(self):
        self.source.add('r2', 'agent-b')
        self.driver._spawn = lambda target, opener, flow: target(opener, flow) if flow['run']['id'] == 'r2' else None
        self.pass_()

        def refuse(uow):
            raise DomainError('maintenance', 'Writes are unavailable during maintenance')
        self.runtime.application.ensure_writes_open = refuse
        with self.assertLogs('qorqut.native_chat.fresh_runs', 'WARNING') as logged:
            self.driver.settle()
        self.assertEqual(len(logged.output), 2)
        self.assertIn('r1', logged.output[0]), self.assertIn('r2', logged.output[1])
        self.assertEqual(sorted(self.driver._flows), ['agent-a', 'agent-b'])    # nothing is let go unrecorded

    def test_a_run_that_adopts_a_conversation_is_named_in_a_warning(self):
        self.source.runs['r1'].update(state='running', agent_id='agent-a', attempts=1, started_at=stamp(NOW), seen_at=stamp(NOW))
        self.bound('agent-a', 'yesterday', NOW + timedelta(seconds=5))
        with self.assertLogs('qorqut.native_chat.fresh_runs', 'WARNING') as logged:
            self.pass_()
        self.assertIn('r1', logged.output[0])
        self.assertEqual(self.state('r1'), ('running', 1, 'yesterday'))


class StoppedRunTests(DriverCase):
    def stopped(self, **last_turn):
        """A run running in an idle conversation whose last turn is this one. Returns the closes asked for."""
        self.source.add('r1', 'agent-a')
        self.passes()
        closed = []

        def handle(agent_id):
            conversation = self.hosts.conversations.get(agent_id)
            status = {'status': 'ok', 'state': 'ready', 'phase': 'idle', 'session_id': conversation, 'last_turn': last_turn}
            return None if conversation is None else NS(client=NS(status=lambda: status))

        def close(agent_id, mode):
            closed.append((agent_id, mode))
            self.hosts.conversations.pop(agent_id)

        self.hosts.handle, self.hosts.close = handle, close
        self.hosts.owner_on_the_way = lambda agent_id: nullcontext(False)
        return closed

    def test_a_refused_sign_in_closes_the_run_at_once_and_abandons_it_the_second_time(self):
        self.source.restarts_idle = True
        closed = self.stopped(status='error', error_kind='sign_in', finished_at=stamp(NOW))
        for _ in range(3):
            self.passes()
        self.assertEqual((len(closed), self.state('r1')[:2], self.source.runs['r1']['result']),
                         (2, ('abandoned', 2), {'reason': "The account's usage limit or sign-in stopped the run before it "
                                                          "was finished"}))

    def test_a_source_that_did_not_ask_for_it_keeps_a_run_that_stopped_working(self):
        closed = self.stopped(status='error', error_kind='usage_limit', finished_at=stamp(NOW))
        self.now += timedelta(hours=2)
        self.passes(3)
        self.assertEqual((closed, self.state('r1')), ([], ('running', 1, 'conversation-1')))


class FullConversationTests(DriverCase):
    def test_a_source_that_did_not_ask_for_it_keeps_a_run_whose_conversation_is_full(self):
        self.source.add('r1', 'agent-a')
        self.passes()
        status = {'status': 'ok', 'state': 'ready', 'phase': 'working', 'session_id': 'conversation-1',
                  'usage': {'tokens': 2_000_000, 'window': 1_000_000}}
        self.hosts.handle = lambda agent_id: NS(client=NS(status=lambda: status))
        self.hosts.close = lambda agent_id, mode: self.fail('the conversation was closed')
        self.passes()
        self.assertEqual(self.state('r1'), ('running', 1, 'conversation-1'))


if __name__ == '__main__':
    unittest.main()
