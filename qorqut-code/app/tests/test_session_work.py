"""Stopping Chat waits for every session that is being opened, closed or replaced (``native_chat/session_work.py``).

``TrackerTests`` is the tracker alone. The other classes stop a real runtime (a new seeded instance, the real lifetime, database,
run drivers, opener and routes) while one piece of session work is held. Its sessions are fakes (``Hosts``), so nothing here can
start a client. Every hold is an event with a limit, and it is let go in cleanup."""
import asyncio
from contextlib import contextmanager
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import

from qorqut_operations.contracts import DomainError

from qorqut.native_chat import chat as chat_module
from qorqut.native_chat import store
from qorqut.native_chat.probe import Observation, ProbeResult
from qorqut.service.lifetime import ShutdownIncomplete

from test_extension_runtime import EXAMPLE, RuntimeCase as RuntimeBase, stop_runtime

LIMIT = 30                       # no wait in this file is longer
COVERED = ('fresh-run-start', 'managed-wake', 'compaction-replace', 'runtime-switch', 'account-restart', 'extension-restart',
           'owner-request')
NOW = '2026-12-01T03:00:00.000000Z'


class TrackerTests(unittest.TestCase):
    def setUp(self):
        from qorqut.native_chat.session_work import SessionWork
        self.work = SessionWork()
        self.go, self.ran = threading.Event(), []
        self.addCleanup(self.go.set)

    def blocked(self, kind='held-work'):
        entered = threading.Event()
        self.work.spawner(kind)(lambda: (entered.set(), self.go.wait(LIMIT)))
        self.assertTrue(entered.wait(LIMIT))

    def test_the_wait_ends_with_the_last_work_and_names_what_is_still_alive_at_its_limit(self):
        self.work.wait(0)
        self.blocked('first'), self.blocked('second')
        with self.assertRaisesRegex(TimeoutError, 'first, second'):
            self.work.wait(.05)
        threading.Timer(.05, self.go.set).start()
        self.work.wait(LIMIT)

    def test_a_hold_refuses_new_work_and_never_what_counted_work_starts_itself(self):
        answers, entered, held = [], threading.Event(), threading.Event()

        def outer():
            entered.set()
            held.wait(LIMIT)
            answers.append(self.work.during('nested', lambda: 'nested'))
            self.work.spawner('inner')(answers.append, 'inner')
        self.work.spawner('outer')(outer)
        self.assertTrue(entered.wait(LIMIT))
        self.work.hold('stop'), self.work.hold('backup')
        for new in (lambda: self.work.spawner('new')(self.ran.append, 1), lambda: self.work.during('new', lambda: self.ran.append(2))):
            with self.assertRaises(DomainError) as refused:
                new()
            self.assertEqual((refused.exception.code, refused.exception.message, refused.exception.retryable),
                             ('maintenance', 'Writes are unavailable during maintenance', True))
        with self.work.unless_held('pass') as admitted:
            self.assertFalse(admitted)
        held.set()
        self.work.wait(LIMIT)
        self.assertEqual((sorted(answers), self.ran), (['inner', 'nested'], []))
        self.work.release('stop')
        self.assertTrue(self.work.held)                                  # the other hold is still set
        self.work.release('backup')
        self.assertEqual(self.work.during('new', lambda: 'accepted'), 'accepted')

    def test_work_for_later_is_kept_until_the_last_hold_ends(self):
        self.work.hold('stop'), self.work.hold('backup')
        self.work.later('restart', lambda: self.ran.append('restart'))
        self.work.release('stop')
        self.work.wait(LIMIT)
        self.assertEqual(self.ran, [])
        self.work.release('backup')
        self.work.wait(LIMIT)
        self.assertEqual(self.ran, ['restart'])

    def test_a_hold_that_looks_first_is_set_only_when_nothing_is_in_flight(self):
        self.blocked('fresh-run-start')
        self.assertFalse(self.work.hold_if_idle('backup', LIMIT))
        self.assertFalse(self.work.held)
        self.go.set()
        self.work.wait(LIMIT)
        self.assertTrue(self.work.hold_if_idle('backup', LIMIT))
        self.assertTrue(self.work.held)

    def passing(self, starts=None):
        """A backend pass that is counted until ``go``, then starts ``starts``; and a look that meets it, on a thread of its
        own, once it waits."""
        entered, waiting, answer = threading.Event(), threading.Event(), []

        def backend_pass():
            with self.work.unless_held('chat-pass'):
                entered.set()
                self.go.wait(LIMIT)
                if starts is not None:
                    self.work.spawner('fresh-run-start')(starts.wait, LIMIT)
        threading.Thread(target=backend_pass, daemon=True).start()
        self.assertTrue(entered.wait(LIMIT))
        wait = self.work._changed.wait
        self.work._changed.wait = lambda timeout=None: (waiting.set(), wait(timeout))[1]
        look = threading.Thread(target=lambda: answer.append(self.work.hold_if_idle('backup', LIMIT)), daemon=True)
        look.start()
        self.assertTrue(waiting.wait(LIMIT))
        self.assertFalse(self.work.held)
        self.go.set()
        look.join(LIMIT)
        return answer

    def test_the_backends_pass_is_no_session_being_opened(self):
        self.assertEqual((self.passing(), self.work.held), ([True], True))

    def test_what_a_pass_started_while_it_was_waited_for_leaves_no_hold(self):
        starts = threading.Event()
        self.addCleanup(starts.set)
        self.assertEqual((self.passing(starts), self.work.held), ([False], False))

    def test_a_pass_that_does_not_end_leaves_no_hold(self):
        with self.work.unless_held('chat-pass'):
            self.assertEqual((self.work.hold_if_idle('backup', 0), self.work.held), (False, False))

    def test_work_that_fails_and_a_thread_that_does_not_start_are_no_longer_counted(self):
        with self.assertRaises(ValueError), self.work.counted('fails'):
            raise ValueError
        with mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError('no thread')), self.assertRaises(RuntimeError):
            self.work.spawner('never')(self.ran.append, 1)
        self.work.wait(0)

    def test_the_restarts_a_sign_in_spreads_over_a_pool_are_not_refused_by_a_hold_that_comes_meanwhile(self):
        from qorqut.native_chat.account_switch import AccountSwitch
        opener = NS(restart=lambda profile, text, key: self.work.during('restart', lambda: self.ran.append(profile['agent_id'])))
        switch = AccountSwitch(NS(session_work=self.work, opener=opener))

        def sessions_of(provider):
            self.work.hold('stop')                                       # the stop begins while the restarts are being prepared
            return [({'agent_id': name}, None) for name in 'abcd']
        with mock.patch.object(switch, 'sessions_of', sessions_of), mock.patch('qorqut.account_state.update_switch'):
            counts = self.work.during('account-restart', lambda: switch.restart_product('claude', 'key'))
        self.assertEqual((counts['restarted'], counts['failed'], sorted(self.ran)), (4, 0, list('abcd')))


class Hosts:
    """The managed runtime as Chat and the opener use it: one conversation per agent, which outlives a service. The first call of
    ``hold`` (``close`` or ``open``) waits until ``release`` is set. ``calls`` is everything that was done to a session."""

    def __init__(self):
        self.sessions, self.hold, self.calls, self.processes, self.count = {}, None, [], [], 0
        self.entered, self.release, self.binds = threading.Event(), threading.Event(), True
        self.gone_first = False  # a close held after its host is gone from the inventory, before it has answered

    def seed(self, agent_id, conversation):
        # A process that only waits: the session registry checks that the process of a bound session exists.
        process = subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)
        self.processes.append(process)
        from qorqut.process_info import start_token
        found = self.sessions[agent_id] = NS(conversation=conversation, process=process, started=start_token(process.pid))
        return found

    def end(self):
        self.release.set()
        for process in self.processes:
            process.kill()
            process.wait(LIMIT)
            process.stdin.close()

    def wait(self, point):
        if self.hold == point and not self.entered.is_set():
            self.entered.set()
            if not self.release.wait(LIMIT):
                raise RuntimeError('the hold was not released')

    def did(self, what):
        return [call[1:] for call in self.calls if call[0] == what]

    # what Chat, the opener and the passes call
    def start(self): pass
    def running_hosts(self): return []
    def refresh(self, agent_id): return False
    def drain_events(self, agent_id): return []
    def snapshot(self, agent_id): return {'phase': 'idle', 'open': agent_id in self.sessions}
    def client_for(self, profile): return 'claude'

    def handle(self, agent_id):
        found = self.sessions.get(agent_id)
        if found is None:
            return None
        return NS(record={'session_id': found.conversation, 'state': 'ready'}, state='ready',
                  client=NS(status=lambda: {'status': 'ok', 'phase': 'idle', 'session_id': found.conversation}))

    def close(self, agent_id, mode='graceful'):
        found = self.sessions.pop(agent_id, None) if self.gone_first else None
        self.wait('close')
        found = found or self.sessions.pop(agent_id, None)
        self.calls.append(('close', agent_id, found and found.conversation))
        return True

    def ensure_open(self, profile, timeout=None, *, new_conversation=False):
        self.wait('open')
        self.count += 1
        self.calls.append(('open', profile['agent_id'], self.seed(profile['agent_id'], f'fresh-{self.count}').conversation))
        return {}

    @staticmethod
    def first_message_uuid(agent_id, key, text):
        return key

    def send_first(self, agent_id, text, message_uuid, deadline):
        self.calls.append(('message', agent_id, message_uuid))

    def observe(self, profile):
        found = self.sessions.get(profile['agent_id'])
        if found is None or not (self.binds or found.conversation == 'old'):
            return ProbeResult('no_session')
        return ProbeResult('live', Observation(
            agent_id=profile['agent_id'], runtime='claude-code', provider='claude', conversation_id=found.conversation,
            transcript_path=None, pid=found.process.pid, started=found.started, transport='managed',
            owner=f'host:{found.process.pid}:{found.started}', capture=False, capture_enabled=False, phase='idle'))


class Stopping:
    """A stop, or another ``call`` that stops Chat, on a thread of its own. ``waiting`` is set once the backend's pass has ended and
    only session work can hold it."""

    def __init__(self, runtime, call=None):
        self.waiting, self.report, self.error = threading.Event(), None, None
        backend = runtime.native_chat.backend
        ended = backend.stop_observer

        def stop_observer(*args, **kwargs):
            ended(*args, **kwargs)
            self.waiting.set()
        backend.stop_observer = stop_observer
        self.thread = threading.Thread(target=self._run, args=(call or runtime.stop,), name='test-stop', daemon=True)
        self.thread.start()

    def _run(self, call):
        try:
            self.report = call()
        except BaseException as error:  # noqa: BLE001 - the test reads it
            self.error = error


class Case(RuntimeBase):
    """A new instance for each test: every one stops a service in a state of its own."""

    def setUp(self):
        type(self).setUpInstance()
        super().setUp()
        self.hosts = Hosts()
        self.addCleanup(self.threads_end)
        self.addCleanup(self.hosts.end)
        for patch in (mock.patch.dict(os.environ, {name: 'off' for name in ('QORQUT_EXPERIENCE_EXTRACTION_AT',
                                                                            'QORQUT_EXPERIENCE_REVIEW_AT', 'QORQUT_WATCHER_AT')}),
                      mock.patch.object(chat_module, 'OPEN_TOTAL_SECONDS', 5.0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.path = list(sys.path)

    @classmethod
    def setUpClass(cls):
        if cls.FOLDER is None:
            raise unittest.SkipTest('the base of the stop tests')

    @classmethod
    def setUpInstance(cls):
        super().setUpClass()

    def covered(self):
        return [thread for thread in threading.enumerate() if thread.name in COVERED]

    def threads_end(self):
        for thread in self.covered():
            thread.join(LIMIT)
            self.assertFalse(thread.is_alive(), thread.name)

    def boot(self, before=None, *, wakes=False, hosts=True):
        """A started runtime. A new agent's own inbox wakes it at once, so wakes are off unless the test is about them."""
        from qorqut.service.runtime import build_runtime
        sys.path[:] = self.path                              # a new process starts from this path
        runtime = build_runtime(self.export, paths=self.paths, make_tables=True)
        chat = runtime.native_chat
        if hosts:
            chat.managed = chat.backend.managed = self.hosts
            chat.probe.observe = self.hosts.observe
            chat.opener._adopt = lambda profile: self.adopt(runtime, profile)
        if not wakes:
            chat.opener.wake = lambda *args, **options: 'waking'
        for driver in {id(d): d for d in (runtime.experience.runs.driver, runtime.watcher.runs.driver,
                                          runtime.workflow_runs.driver)}.values():
            driver._pace = .05
        if before is not None:
            before(runtime)
        self.addCleanup(stop_runtime, runtime)
        runtime.start()
        return runtime

    def adopt(self, runtime, profile):
        """What ``NativeChat.adopt_session`` does once the client's own hook has run: the conversation the session runs becomes
        the agent's selected one, in a writer unit."""
        observed = self.hosts.observe(profile).observation
        if observed is not None:
            with runtime.application.writer_admission.writer(), runtime.database.transaction() as uow:
                self.own(uow, observed)

    @staticmethod
    def own(uow, observed):
        binding = {'runtime': observed.runtime, 'pid': observed.pid, 'started': observed.started,
                   'owner': f'{observed.pid}:{observed.started}'}
        uow.connection.execute("INSERT INTO native_session_owners VALUES(?,?,?,1,'running') ON CONFLICT(agent_id) DO UPDATE SET "
                               'consumer_id=excluded.consumer_id, binding_json=excluded.binding_json, generation=generation+1',
                               (observed.agent_id, observed.conversation_id, json.dumps(binding)))

    def held(self, before, point, **options):
        self.hosts.hold = point
        runtime = self.boot(before, **options)
        self.assertTrue(self.hosts.entered.wait(LIMIT), 'nothing reached the hold')
        return runtime

    def stopped_while_held(self, runtime):
        """Stop while the work is held: the stop must wait for it, and once it has answered nothing may be left to happen."""
        stopping = Stopping(runtime)
        self.assertTrue(stopping.waiting.wait(LIMIT))
        stopping.thread.join(.5)
        self.assertTrue(stopping.thread.is_alive(), 'the stop did not wait for the session work in flight')
        self.refuses_new_work(runtime)
        self.hosts.release.set()
        stopping.thread.join(LIMIT)
        self.assertFalse(stopping.thread.is_alive())
        self.assertIsNone(stopping.error)
        self.assertTrue(stopping.report.clean)
        self.assertEqual(self.covered(), [])

    def refuses_new_work(self, runtime):
        """What was in flight may finish; whatever comes now is refused and touches no session, also for another agent."""
        opener, calls = runtime.native_chat.opener, list(self.hosts.calls)
        wake = type(opener).wake                                         # the runtime's own may be switched off (``boot``)
        for name in ('ordubashy', 'learning-applier'):
            agent_id = self.created['agents'][name]
            if not opener.offered(agent_id):
                continue
            profile = self.profile(runtime, agent_id)
            attempts = [lambda: wake(opener, profile, 'attention', wait=True, force=True), lambda: opener.open(profile, 'text', 'key-1'),
                        lambda: opener.replace(profile, None, lambda: 'text', 'key-2'), lambda: opener.restart(profile, 'text', 'key-3')]
            try:
                answer = wake(opener, profile, 'attention', force=True)
            except DomainError as error:
                answer = error.code
            # An agent whose open runs already is answered that it is waking; nothing is started for it.
            self.assertIn(answer, ('waking', 'maintenance') if agent_id == self.agent else ('maintenance',))
            for new in attempts:
                with self.assertRaises(DomainError) as refused:
                    new()
                self.assertEqual(refused.exception.code, 'maintenance')
        self.assertEqual(self.hosts.calls, calls)

    # ----- runs that wait to be started ---------------------------------------------------------------------------------

    def old_session(self, uow, agent_id):
        self.hosts.seed(agent_id, 'old')
        observed = self.hosts.observe({'agent_id': agent_id}).observation
        self.own(uow, observed)
        store.create_session(uow.connection, observed, '2026-12-01T00:00:00.000000Z')

    def experience_run(self, runtime):
        from qorqut.dashboard_preferences import testing_mode
        testing_mode(self.paths.runtime, self.created['owner_principal_id'], {'enabled': True})
        self.agent, self.table = self.created['agents']['learning-applier'], 'experience_runs'
        with runtime.database.transaction() as uow:
            uow.connection.execute("INSERT INTO experience_runs(id,kind,state,slot,window_start,window_end,queued_at) "
                                   "VALUES('run-1','extraction','queued',?,?,?,?)", (NOW,) * 4)
            self.old_session(uow, self.agent)

    def watcher_run(self, runtime):
        from qorqut.agents.global_scope import active_role_holder
        from qorqut.watcher.runs import WATCHER_ROLE
        with runtime.database.transaction() as uow:
            self.agent, self.table = active_role_holder(uow.connection, WATCHER_ROLE), 'watcher_runs'
            uow.connection.execute("INSERT INTO watcher_runs(id,state,slot,window_start,window_end,queued_at) "
                                   "VALUES('run-1','queued',?,?,?,?)", (NOW,) * 4)
            self.old_session(uow, self.agent)

    def workflow_run(self, runtime, state='queued'):
        self.agent, self.table = self.created['agents']['ordubashy'], 'workflow_runs'
        runtime.workflow_runs.engine.view = lambda identity: {'run': {'add': None}}      # the engine's record of the run
        done = NOW if state == 'done' else None
        with runtime.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO workflow_runs(id,workflow_ref,agent_id,session,state,requested_by,requested_kind,engine_run_id,"
                "conversation_id,queued_at,finished_at,engine_settled_at) VALUES('run-1','core/fake',?,'fresh',?,?,'owner','engine-1',?,?,?,?)",
                (self.agent, state, self.created['owner_principal_id'], 'old' if done else None, NOW, done, done))
            self.old_session(uow, self.agent)

    def finished_workflow_run(self, runtime):
        self.workflow_run(runtime, 'done')

    def run_row(self):
        """``(state, attempts, conversation)`` of the run, read from the file after the runtime closed it."""
        connection = sqlite3.connect(f'file:{self.paths.database}?mode=ro', uri=True)
        try:
            return connection.execute(f'SELECT state,attempts,conversation_id FROM {self.table} WHERE id=?', ('run-1',)).fetchone()
        finally:
            connection.close()

    def until(self, true, what):
        deadline = time.monotonic() + LIMIT
        while not true():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(.01)

    def profile(self, runtime, agent_id):
        with runtime.database.read() as uow:
            return store.active_profile(uow.connection, agent_id, self.paths)


class StopTests(Case):
    FOLDER = EXAMPLE

    def test_a_start_held_before_its_close_leaves_the_old_session_untouched_and_the_run_waiting(self):
        entered = threading.Event()

        def before(runtime):
            self.experience_run(runtime)
            driver = runtime.experience.runs.driver
            start = driver._open
            driver._open = lambda *args: (entered.set(), self.hosts.release.wait(LIMIT), start(*args))
        runtime = self.boot(before)
        self.assertTrue(entered.wait(LIMIT))
        self.stopped_while_held(runtime)
        self.assertEqual((self.hosts.calls, self.hosts.sessions[self.agent].conversation), ([], 'old'))
        self.assertEqual(self.run_row(), ('queued', 1, None))

    def cancelled_after_the_close(self, source):
        self.stopped_while_held(self.held(source, 'close'))
        self.assertEqual(self.hosts.calls, [('close', self.agent, 'old')])
        self.assertEqual(self.run_row(), ('queued', 1, None))

    def test_a_start_held_at_its_close_opens_nothing_and_the_next_service_sends_its_one_first_message(self):
        self.cancelled_after_the_close(self.experience_run)
        second = self.boot()
        self.until(lambda: self.run_row()[2], 'the second service did not start the run')
        self.assertTrue(second.stop().clean)
        self.assertEqual(self.hosts.did('message'), [(self.agent, 'experience:run-1:2')])
        self.assertEqual(self.run_row(), ('running', 2, 'fresh-1'))

    def test_a_run_waits_unmarked_while_writes_are_closed_and_starts_by_itself_once_they_open(self):
        runtime = self.boot()
        admission, driver, looks = runtime.application.writer_admission, runtime.experience.runs.driver, []
        start = driver._start
        driver._start = lambda *args: (looks.append(None), start(*args))
        admission.close_and_wait(timeout=5)                  # as the release drain does, while Chat goes on (transport/http.py)
        self.experience_run(runtime)
        self.until(lambda: (runtime.native_chat.backend.wake(), len(looks) > 4)[1], 'the passes did not go on')
        self.assertEqual((self.hosts.calls, self.run_row()), ([], ('queued', 0, None)))
        admission.open()
        self.until(lambda: (runtime.native_chat.backend.wake(), self.run_row()[2])[1], 'the run did not start')
        self.assertEqual(self.run_row(), ('running', 1, 'fresh-1'))
        self.assertEqual(self.hosts.did('message'), [(self.agent, 'experience:run-1:1')])

    def test_a_watcher_start_is_waited_for(self):
        self.cancelled_after_the_close(self.watcher_run)

    def test_a_workflow_start_is_waited_for(self):
        self.cancelled_after_the_close(self.workflow_run)

    def test_a_start_held_at_its_open_is_finished_and_recorded(self):
        self.stopped_while_held(self.held(self.experience_run, 'open'))
        self.assertEqual(self.hosts.did('message'), [(self.agent, 'experience:run-1:1')])
        self.assertEqual(self.run_row(), ('running', 1, 'fresh-1'))

    def test_the_replacement_after_a_finished_run_is_finished_once_its_close_began(self):
        self.stopped_while_held(self.held(self.finished_workflow_run, 'close'))
        self.assertEqual([call[0] for call in self.hosts.calls if call[0] != 'message'], ['close', 'open'])
        self.assertEqual(len(set(self.hosts.did('message'))), 1)
        self.assertEqual(self.run_row()[0], 'done')
        self.boot().stop()
        self.assertEqual(len(self.hosts.did('close')), 1)                # recorded: the next service does not do it again

    def test_an_ordinary_wake_is_waited_for(self):
        self.agent = self.created['agents']['ordubashy']
        self.hosts.hold = 'open'
        runtime = self.boot(wakes=True)
        runtime.native_chat.opener.wake_quietly(self.profile(runtime, self.agent), 'attention')   # unless its inbox woke it
        self.assertTrue(self.hosts.entered.wait(LIMIT))
        self.stopped_while_held(runtime)
        self.assertEqual(len(self.hosts.did('open')), 1)

    def test_a_start_past_the_limit_leaves_the_stop_incomplete_and_the_instance_held_until_a_later_stop(self):
        first = self.held(self.experience_run, 'close')
        chat, limits = first.native_chat, []
        bounded = chat.stop_observer
        chat.stop_observer = lambda timeout: (limits.append(timeout), bounded(.3))
        with (mock.patch('qorqut.service.lifetime.ADMISSION_DRAIN_SECONDS', .3), self.assertRaises(ShutdownIncomplete) as raised,
              self.assertLogs('qorqut.native_chat.fresh_runs', logging.WARNING) as logged):
            first.stop()
        report = raised.exception.report
        self.assertEqual((limits, [name for name, _ in report.failed]), ([20], ['native_chat', 'write admission']))
        self.assertIn('fresh-run-start', report.failed[0][1])
        self.assertIn('run-1', logged.output[0])
        self.assertEqual((report.database_closed, report.ownership_released), (False, False))
        with first.database.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT state FROM experience_runs').fetchone()[0], 'running')
        with self.assertRaises(DomainError) as refused:
            self.boot()                                                  # the instance still belongs to the first
        self.assertEqual(refused.exception.code, 'instance_in_use')
        self.hosts.release.set()
        chat.stop_observer = bounded
        self.assertTrue(first.stop().clean)
        self.assertEqual(self.covered(), [])
        second = self.boot()
        self.until(lambda: self.run_row()[2], 'the second service did not start the run')
        self.assertTrue(second.stop().clean)
        messages = self.hosts.did('message')
        self.assertEqual(messages, [(self.agent, 'experience:run-1:2')])

    def test_an_open_past_the_limit_is_reported_and_its_last_writes_still_reach_the_open_database(self):
        runtime = self.held(self.experience_run, 'open')
        chat = runtime.native_chat
        bounded = chat.stop_observer
        chat.stop_observer = lambda timeout: bounded(.3)
        with mock.patch('qorqut.service.lifetime.ADMISSION_DRAIN_SECONDS', .3), self.assertRaises(ShutdownIncomplete) as raised:
            runtime.stop()
        report = raised.exception.report
        self.assertEqual([name for name, _ in report.failed], ['native_chat', 'write admission'])
        self.assertEqual((report.clean, report.database_closed, report.ownership_released), (False, False, False))
        self.hosts.release.set()
        chat.stop_observer = bounded
        self.assertTrue(runtime.stop().clean)
        self.assertEqual((self.hosts.did('message'), self.run_row()),
                         ([(self.agent, 'experience:run-1:1')], ('running', 1, 'fresh-1')))

    def test_a_recovery_window_opens_only_after_the_last_write_of_an_open_in_flight(self):
        from qorqut.managed_runtime.state import state_root
        from qorqut.storage.host_writers import ManagedHostWriters
        from qorqut_operations.storage.quiescence import KnownZeroWriters
        runtime = self.held(self.experience_run, 'open')
        # No host folder exists here: the fake sessions are not what the barrier's own inventory is asked about in this test.
        runtime.register_recovery_writers(host_writers=ManagedHostWriters(lambda: state_root(runtime.paths)),
                                          browser_writers=KnownZeroWriters('browser'))
        inside = []

        def window():
            with runtime.recovery_quiescence(timeout=60):
                inside.append((self.run_row(), runtime.application.writer_admission.admitted, self.covered()))
        work, waiting = runtime.native_chat.session_work, threading.Event()
        wait = work.wait
        work.wait = lambda timeout: (waiting.set(), wait(timeout))[1]
        stopping = Stopping(runtime, window)
        self.assertTrue(waiting.wait(LIMIT))
        stopping.thread.join(.5)
        self.assertEqual((stopping.thread.is_alive(), inside), (True, []))
        self.refuses_new_work(runtime)
        self.hosts.release.set()
        stopping.thread.join(60)
        self.assertEqual((stopping.thread.is_alive(), stopping.error), (False, None))
        self.assertEqual(inside, [(('running', 1, 'fresh-1'), 0, [])])
        self.assertFalse(runtime.native_chat.session_work.held)          # the window started Chat again
        self.assertTrue(runtime.stop().clean)

    def test_a_start_that_gave_up_on_its_own_does_not_hold_the_stop(self):
        self.hosts.binds = False                                         # the fresh session never becomes ready
        with mock.patch.object(chat_module, 'OPEN_TOTAL_SECONDS', .3):
            runtime = self.boot(self.experience_run)
            self.until(lambda: self.hosts.did('open') and not self.covered(), 'the start did not end')
            self.assertTrue(runtime.stop().clean)
        self.assertEqual(self.run_row(), ('queued', 1, None))

    def test_a_service_start_that_fails_waits_for_the_session_start_in_flight(self):
        def before(runtime):
            self.experience_run(runtime)
            ended = runtime.native_chat.backend.stop_observer
            runtime.native_chat.backend.stop_observer = lambda *args, **kwargs: (ended(*args, **kwargs), self.hosts.release.set())

            def fail(*args, **kwargs):
                self.assertTrue(self.hosts.entered.wait(LIMIT))
                raise RuntimeError('a later service did not start')
            runtime.changes.start_external_writer_ticker = fail
        self.hosts.hold = 'close'
        with self.assertRaisesRegex(RuntimeError, 'a later service did not start'):
            self.boot(before)
        self.assertEqual(self.covered(), [])
        self.assertEqual((self.hosts.did('open'), self.run_row()), ([], ('queued', 1, None)))

    def test_chat_that_is_stopped_and_started_again_takes_new_work_and_runs_the_restart_it_kept(self):
        runtime = self.boot(wakes=True)
        chat, agent_id = runtime.native_chat, self.created['agents']['ordubashy']
        profile = self.profile(runtime, agent_id)
        chat.stop_observer(LIMIT)                                        # a wake of its own inbox has ended with it
        self.hosts.seed(agent_id, 'old')
        self.hosts.calls.clear()
        runtime.extension_restarts.changed([NS(extension='network', what='switch', affected=[agent_id])])
        with self.assertRaises(DomainError) as refused:
            chat.opener.wake(profile, 'attention', wait=True, force=True)
        self.assertEqual((refused.exception.code, refused.exception.retryable), ('maintenance', True))
        self.assertEqual((self.hosts.calls, self.covered()), ([], []))
        chat.start()
        self.until(lambda: self.hosts.did('message'), 'the restart that was kept did not run')
        self.assertEqual([call[0] for call in self.hosts.calls][:2], ['close', 'open'])
        self.until(lambda: not self.covered(), 'the restart did not end')
        self.assertEqual(chat.opener.wake(profile, 'attention', wait=True, force=True), 'live')
        self.assertTrue(runtime.stop().clean)

    def test_a_restart_by_an_agent_is_refused_during_a_stop_with_its_session_left_open(self):
        runtime = self.boot()
        agent_id = self.created['agents']['ordubashy']
        self.hosts.seed(agent_id, 'old')
        runtime.native_chat.stop_observer(LIMIT)
        with self.assertRaises(DomainError) as refused:
            runtime.terminal_control._execute({'agent_id': agent_id}, 'restart', None, None, 'key')
        self.assertEqual(refused.exception.code, 'not_delivered')
        self.assertEqual((self.hosts.calls, self.hosts.sessions[agent_id].conversation), ([], 'old'))

    def test_a_replacement_is_refused_before_its_close_once_the_service_takes_no_new_writes(self):
        runtime = self.boot()
        self.agent = self.created['agents']['ordubashy']
        with runtime.database.transaction() as uow:
            self.old_session(uow, self.agent)
        runtime.application.writer_admission.begin_shutdown()            # the first thing a stop does, before it asks Chat
        profile, opener = self.profile(runtime, self.agent), runtime.native_chat.opener
        for replaced in (lambda: opener.replace(profile, 'old', lambda: 'text', 'key-1'), lambda: opener.restart(profile, 'text', 'key-2')):
            with self.assertRaises(DomainError) as refused:
                replaced()
            self.assertEqual(refused.exception.code, 'maintenance')
        self.assertEqual((self.hosts.calls, self.hosts.sessions[self.agent].conversation), ([], 'old'))

    def test_a_stop_with_nothing_in_flight_does_not_wait(self):
        runtime = self.boot()
        begun = time.monotonic()
        runtime.native_chat.stop_observer(20)
        self.assertLess(time.monotonic() - begun, 5)
        self.assertTrue(runtime.stop().clean)

    # ----- the owner's own requests -------------------------------------------------------------------------------------

    def request(self, runtime, tail, body):
        """The owner's POST on a thread of its own, through the real route. ``answer`` gets its status or its refusal."""
        from qorqut.native_chat import http

        async def stream():
            yield json.dumps(body).encode()
        request = NS(method='POST', headers={'content-type': 'application/json'}, query_params={}, stream=stream)
        answer = []

        def run():
            try:
                parts = ['root', 'agents', self.agent, 'chat', tail]
                answer.append(asyncio.run(http.route(runtime, request, self.created['owner_principal_id'], parts, 'r')).status_code)
            except Exception as error:  # noqa: BLE001 - the test reads it
                answer.append(getattr(error, 'code', repr(error)))
        thread = threading.Thread(target=run, name='owner-request', daemon=True)
        thread.start()
        return thread, answer

    def owner_request(self, tail, body, point, seed=False):
        runtime = self.boot()
        self.agent = self.created['agents']['ordubashy']
        if seed:
            with runtime.database.transaction() as uow:
                self.old_session(uow, self.agent)
        self.hosts.hold = point
        thread, answer = self.request(runtime, tail, body)
        self.until(lambda: self.hosts.entered.is_set() or answer, 'the request did nothing')
        self.assertEqual(answer, [])
        self.stopped_while_held(runtime)
        thread.join(LIMIT)
        return answer

    def test_an_owners_message_that_is_opening_a_session_is_waited_for(self):
        answer = self.owner_request('messages', {'text': 'hello', 'idempotency_key': 'key-00000001'}, 'open')
        self.assertEqual((len(self.hosts.did('open')), len(answer)), (1, 1))

    def test_a_clear_is_waited_for_and_recorded(self):
        answer = self.owner_request('clear', {'idempotency_key': 'key-00000001'}, 'close', seed=True)
        self.assertEqual(answer, [200])
        self.assertEqual([call[0] for call in self.hosts.calls][:2], ['close', 'open'])


OPENING = 'An agent session is still being opened, so the backup did not start.'


class Inventory:
    """The host writer inventory over the fake sessions: a window is refused while one is open, as for a real host. With
    ``blind`` it sees none."""

    def __init__(self, hosts, real, blind=False):
        self.hosts, self.real, self.blind = hosts, real, blind

    def inventory_and_freeze(self, *, timeout):
        if self.hosts.sessions and not self.blind:
            raise DomainError('recovery_not_quiescent', 'Live managed agent sessions require explicit close', retryable=True,
                              details={'open_session': 'agent'})
        return self.real.inventory_and_freeze(timeout=timeout)

    def thaw(self):
        return None


class BackupWindowTests(Case):
    """``Runtime.recovery_quiescence`` with session work in flight: it waits, or it refuses before anything is stopped. The
    wait's limit is recorded and then spent at once or not at all, so no test waits for time to pass."""
    FOLDER = EXAMPLE

    def quiescer(self, runtime, blind=False):
        from qorqut.managed_runtime.state import state_root
        from qorqut.storage.host_writers import ManagedHostWriters
        from qorqut_operations.storage.quiescence import BoundedWriter, KnownZeroWriters
        real = ManagedHostWriters(lambda: state_root(runtime.paths))
        runtime.register_recovery_writers(host_writers=Inventory(self.hosts, real, blind),
                                          browser_writers=KnownZeroWriters('browser'))
        patch = mock.patch.object(BoundedWriter, 'drain', autospec=True, side_effect=BoundedWriter.drain)
        self.drain = patch.start()                               # every stop the barrier asks of a service
        self.addCleanup(patch.stop)
        return runtime

    def backup_wait(self, runtime, then=None, *, expire=False):
        """The window's own wait: its limit is recorded, ``then`` happens, and with ``expire`` the limit is over at once."""
        work, limits = runtime.native_chat.session_work, []
        real = work.wait

        def wait(timeout):
            work.wait = real
            limits.append(timeout)
            if then is not None:
                then()
            real(0 if expire else LIMIT)
        work.wait = wait
        return limits

    def stuck(self, runtime):
        """A session start that does not end until the event is set."""
        go, entered = threading.Event(), threading.Event()
        runtime.native_chat.session_work.spawner('stuck-start')(lambda: (entered.set(), go.wait(LIMIT)))
        self.addCleanup(go.set)
        self.assertTrue(entered.wait(LIMIT))
        return go

    def refused(self, runtime, code, message=None, **options):
        with self.assertRaises(DomainError) as refused:
            with runtime.recovery_quiescence(**{'timeout': 60, **options}):
                self.fail('the window was entered')
        self.assertEqual((refused.exception.code, refused.exception.retryable), (code, True))
        if message is not None:
            self.assertEqual(refused.exception.message, message)

    def gate(self, runtime):
        with runtime.database.read() as uow:
            row = uow.repository('maintenance_state').get('service')
        return None if row is None else dict(row)

    def writes(self, runtime):
        self.assertEqual(self.invoke(runtime, 'tasks_create', {'title': 'Synthetic task'}).status, 'ok')

    def opens(self, runtime, name='ordubashy'):
        """A new start is accepted and opens a session; it is closed again, so that it refuses no later window."""
        opener, agent_id = runtime.native_chat.opener, self.created['agents'][name]
        self.assertEqual(type(opener).wake(opener, self.profile(runtime, agent_id), 'attention', wait=True, force=True), 'live')
        self.hosts.sessions.pop(agent_id)

    def test_a_start_that_does_not_end_refuses_the_window_before_anything_is_stopped(self):
        runtime = self.quiescer(self.held(self.experience_run, 'open'))
        gate = self.gate(runtime)
        limits = self.backup_wait(runtime, expire=True)
        self.refused(runtime, 'sessions_opening', OPENING)
        self.assertTrue(19 < limits[0] <= 20, limits)
        self.assertEqual(self.drain.call_count, 0)
        self.assertEqual(self.gate(runtime), gate)
        self.assertFalse(runtime.application.writer_admission.refusing)
        self.assertFalse(runtime.native_chat.session_work.held)
        self.writes(runtime)
        self.hosts.release.set()
        self.assertTrue(runtime.stop().clean)
        again = self.boot()
        self.assertEqual(self.gate(again), gate)
        self.writes(again)

    def test_the_wait_is_never_longer_than_the_callers_timeout(self):
        runtime = self.quiescer(self.boot())
        self.stuck(runtime)
        limits = self.backup_wait(runtime, expire=True)
        self.refused(runtime, 'sessions_opening', timeout=5)
        self.assertTrue(3 < limits[0] <= 5, limits)

    def test_the_barrier_gets_the_time_that_is_left_and_at_least_a_second(self):
        runtime = self.quiescer(self.boot())
        real, given = runtime.recovery_quiescer.quiesce, []
        runtime.recovery_quiescer.quiesce = lambda **kwargs: (given.append(kwargs), real(**{**kwargs, 'timeout': 60}))[1]
        for caller, spent in ((60, 19), (5, 30)):
            now = [1000.0]
            self.backup_wait(runtime, lambda: now.__setitem__(0, now[0] + spent))
            with mock.patch('qorqut.service.runtime.time', NS(monotonic=lambda: now[0])):
                with runtime.recovery_quiescence(timeout=caller):
                    pass
        self.assertEqual(given, [{'timeout': 41}, {'timeout': 1}])

    def test_with_nothing_in_flight_the_window_does_not_wait(self):
        runtime = self.quiescer(self.boot())
        # Chat keeps running, so that each window stops and starts it again. Its passes do nothing from here on.
        backend, passed = runtime.native_chat.backend, threading.Event()
        backend.run_once = passed.set
        backend.wake()
        self.assertTrue(passed.wait(LIMIT))                              # so no pass of its own is in flight
        runtime.native_chat.session_work.wait(LIMIT)                     # nor anything the service's start began
        changed = runtime.native_chat.session_work._changed
        for look_first in (False, True):
            with mock.patch.object(changed, 'wait', side_effect=AssertionError('the window waited')):
                with runtime.recovery_quiescence(timeout=60, look_first=look_first):
                    self.assertTrue(runtime.native_chat.session_work.held)
            self.assertFalse(runtime.native_chat.session_work.held)

    def test_a_window_that_looks_first_holds_nothing_back_while_a_start_is_in_flight(self):
        runtime = self.quiescer(self.boot())
        work = runtime.native_chat.session_work
        self.stuck(runtime)
        with mock.patch.object(work, 'hold', side_effect=AssertionError('a hold was set')), \
                mock.patch.object(work, 'wait', side_effect=AssertionError('the window waited')):
            self.refused(runtime, 'sessions_opening', OPENING, look_first=True)
        self.assertEqual((self.drain.call_count, work.held), (0, False))
        self.opens(runtime)

    def test_a_start_cancelled_in_time_lets_the_window_in_and_runs_again_afterwards(self):
        self.hosts.gone_first = True
        runtime = self.quiescer(self.held(self.experience_run, 'close'))
        self.backup_wait(runtime, self.hosts.release.set)
        with runtime.recovery_quiescence(timeout=60):
            self.assertEqual((self.covered(), self.hosts.calls), ([], [('close', self.agent, 'old')]))
        self.until(lambda: self.run_row()[2], 'the run did not start again')
        self.assertTrue(runtime.stop().clean)
        self.assertEqual(self.hosts.did('message'), [(self.agent, 'experience:run-1:2')])
        self.assertEqual(self.run_row(), ('running', 2, 'fresh-1'))

    def test_a_start_that_ends_with_an_open_session_refuses_and_the_run_goes_on(self):
        runtime = self.quiescer(self.held(self.experience_run, 'open'))
        gate = self.gate(runtime)
        self.backup_wait(runtime, self.hosts.release.set)
        self.refused(runtime, 'agent_sessions_open', 'An agent session is open, so the backup did not start.')
        self.assertEqual((self.drain.call_count, self.gate(runtime)), (0, gate))
        self.assertFalse(runtime.native_chat.session_work.held)
        self.until(lambda: self.run_row()[2], 'the run was not recorded')
        self.assertTrue(runtime.stop().clean)
        self.assertEqual(self.hosts.did('message'), [(self.agent, 'experience:run-1:1')])
        self.assertEqual(self.run_row(), ('running', 1, 'fresh-1'))

    def test_new_starts_are_accepted_after_a_refusal_a_failure_inside_and_a_success(self):
        runtime = self.quiescer(self.boot())
        go = self.stuck(runtime)
        during = []
        self.backup_wait(runtime, lambda: during.append(self.refuses_wake(runtime)), expire=True)
        self.refused(runtime, 'sessions_opening')
        self.assertEqual(during, ['maintenance'])
        self.opens(runtime)
        go.set()
        with self.assertRaisesRegex(RuntimeError, 'inside'):
            with runtime.recovery_quiescence(timeout=60):
                self.assertEqual(self.refuses_wake(runtime), 'maintenance')
                raise RuntimeError('a failure inside the window')
        self.opens(runtime)
        with runtime.recovery_quiescence(timeout=60):
            pass
        self.opens(runtime)

    def refuses_wake(self, runtime):
        with self.assertRaises(DomainError) as refused:
            self.opens(runtime)
        return refused.exception.code

    def change(self, runtime, *names):
        """A committed change of extensions for the open sessions of ``names``."""
        runtime.extension_restarts.changed([NS(extension='network', what='switch',
                                               affected=[self.created['agents'][name] for name in names])])

    def restarted(self):
        self.until(lambda: self.hosts.did('message') and not self.covered(), 'the restart that was kept did not run')
        self.assertEqual([call[0] for call in self.hosts.calls][:2], ['close', 'open'])

    def test_a_restart_kept_during_the_window_runs_after_it(self):
        runtime = self.quiescer(self.boot())
        with runtime.recovery_quiescence(timeout=60):
            self.hosts.seed(self.created['agents']['ordubashy'], 'old')
            self.change(runtime, 'ordubashy')
            self.assertEqual((self.hosts.calls, self.covered()), ([], []))
        self.restarted()

    def test_a_restart_kept_during_a_refused_window_runs_after_the_refusal(self):
        runtime = self.quiescer(self.boot())
        self.stuck(runtime)

        def meanwhile():
            self.hosts.seed(self.created['agents']['ordubashy'], 'old')
            self.change(runtime, 'ordubashy')
            self.assertEqual((self.hosts.calls, self.covered()), ([], []))
        self.backup_wait(runtime, meanwhile, expire=True)
        self.refused(runtime, 'sessions_opening')
        self.restarted()

    def test_a_restart_of_two_sessions_in_flight_is_finished_before_the_barrier_begins(self):
        from qorqut.dashboard_preferences import testing_mode
        testing_mode(self.paths.runtime, self.created['owner_principal_id'], {'enabled': True})
        names = ('ordubashy', 'learning-applier')

        def before(runtime):
            with runtime.database.transaction() as uow:
                for name in names:
                    self.old_session(uow, self.created['agents'][name])
        # The inventory sees no session, so that the look before the hold passes while the batch runs.
        runtime = self.quiescer(self.boot(before), blind=True)
        self.hosts.hold = 'close'
        self.change(runtime, *names)
        self.assertTrue(self.hosts.entered.wait(LIMIT))
        self.backup_wait(runtime, self.hosts.release.set)
        with runtime.recovery_quiescence(timeout=60):
            self.assertEqual(self.covered(), [])
            self.assertEqual((len(self.hosts.did('close')), len(self.hosts.did('open')), len(self.hosts.did('message'))),
                             (2, 2, 2))

    def test_the_hold_of_a_stop_stays_when_the_window_ends(self):
        runtime = self.quiescer(self.boot())
        chat, real = runtime.native_chat, runtime.recovery_quiescer.quiesce

        @contextmanager
        def quiesce(**kwargs):
            with real(**kwargs) as proof:
                yield proof
            chat.stop_observer(LIMIT)                    # the service's stop comes as the services are back
        runtime.recovery_quiescer.quiesce = quiesce
        with runtime.recovery_quiescence(timeout=60):
            self.hosts.seed(self.created['agents']['ordubashy'], 'old')
            self.change(runtime, 'ordubashy')
        self.assertTrue(chat.session_work.held)
        self.assertEqual(self.refuses_wake(runtime), 'maintenance')
        self.assertEqual((self.hosts.calls, self.covered()), ([], []))
        chat.start()
        self.restarted()


class RealManagerTests(Case):
    """The real managed runtime, up to the launch itself: nothing is started."""
    FOLDER = EXAMPLE

    def test_a_wake_in_flight_does_not_make_its_lock_file_after_the_stop(self):
        from qorqut.managed_runtime import manager, state as layout
        agent_id = self.agent = self.created['agents']['ordubashy']
        lock = layout.agent_state(self.paths, agent_id) / 'lifecycle.lock'

        def before(runtime):
            managed = runtime.native_chat.managed
            opening = managed.ensure_open

            def ensure_open(*args, **kwargs):
                if args[0]['agent_id'] == agent_id:
                    self.hosts.wait('open')
                return opening(*args, **kwargs)
            managed.ensure_open = ensure_open
            managed._launch = mock.Mock(side_effect=manager.ManagedError('driver_unavailable', 'Nothing is launched in this test'))
        self.hosts.hold = 'open'
        runtime = self.boot(before, wakes=True, hosts=False)
        runtime.native_chat.opener.wake_quietly(self.profile(runtime, agent_id), 'attention')     # unless its inbox woke it
        self.assertTrue(self.hosts.entered.wait(LIMIT))
        self.assertFalse(lock.exists())
        self.stopped_while_held(runtime)
        self.assertTrue(lock.exists())                                   # the open went on to the real lock, before the stop ended


del Case, RuntimeBase


if __name__ == '__main__':
    unittest.main()
