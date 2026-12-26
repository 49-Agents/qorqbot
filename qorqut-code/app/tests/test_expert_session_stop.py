"""Stopping the service waits for what the owner asks of an expert session, and a backup window is opened beside one that works.

The service is a real runtime on a new seeded instance, with the real expert parts (``expert_agents/service.build``), composed as
``service/main.py`` composes them. Only the launcher and the host client are stand-ins, so nothing here can start a client. Every
hold is an event with a limit, and it is let go in cleanup."""
import isolated_cli_environment  # noqa: F401 - keeps the real client homes out of the launch environment

import asyncio
import json
import sqlite3
import threading
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError

from qorqut.expert_agents import classes, service
from qorqut.expert_agents import runtime as runtime_module
from qorqut.service.lifetime import ShutdownIncomplete

import test_expert_agents_wiring as wiring
import test_session_work as base
from test_session_work import LIMIT

WRITES_PAUSED = ('maintenance', 'Writes are unavailable during maintenance')     # as the agent chat answers
CASE, = base.StopTests.__bases__     # ``test_session_work`` removes the name, so that no test file runs its base class


class ExpertCase(CASE):
    """``hosts.hold`` names the point that waits: ``key`` (before the session's key is written), ``host`` (before its host is
    started) or ``message`` (inside the host's answer to the message)."""

    def setUp(self):
        super().setUp()
        self.launcher = wiring.FakeLauncher()
        start = self.launcher.start_host

        def start_host(*args, **kwargs):
            self.hosts.wait('host')
            host = start(*args, **kwargs)
            if not hasattr(host.held, 'real_send'):
                host.held.real_send = host.held.send
                host.held.send = lambda *message: (self.hosts.wait('message'), host.held.real_send(*message))[1]
            return host
        self.launcher.start_host = start_host
        for patch in (mock.patch.object(runtime_module, 'find_executable', lambda program, env: '/nonexistent/' + program),
                      mock.patch.object(service, '_providers', lambda parts: lambda: wiring.PROVIDERS)):
            patch.start()
            self.addCleanup(patch.stop)
        folder = self.paths.expert_agents / classes.LOADED_CLASSES / wiring.CLASS
        folder.mkdir(parents=True, exist_ok=True)
        (folder / classes.CLASS_FILE).write_text(wiring.yaml.safe_dump(wiring.DEFINITION, sort_keys=False), encoding='utf-8')
        (folder / classes.INSTRUCTIONS).write_text(wiring.INSTRUCTIONS, encoding='utf-8')
        (folder / classes.MESSAGE_HOOK).write_text(wiring.MESSAGE_HOOK, encoding='utf-8')
        self.session = None

    def serve(self):
        def compose(runtime):
            runtime.expert_agents = service.build(runtime, endpoint=wiring.ENDPOINT + '/mcp')
            expert = runtime.expert_agents.runtime
            expert._launcher_given, issue = self.launcher, expert.issue_credential
            expert.issue_credential = lambda *args: (self.hosts.wait('key'), issue(*args))[1]
        runtime = self.boot(compose)
        if self.session is None:
            self.session = self.post(runtime, 'sessions', body={'class': wiring.CLASS, 'provider': 'claude'})[1]['id']
        return runtime

    def post(self, runtime, *tail, body=None):
        """``(status, data)`` of the owner's request through the real route, or ``(code, message)`` of its refusal."""
        async def stream():
            yield json.dumps(body or {}).encode()
        request = NS(method='POST', headers={'content-type': 'application/json'}, query_params={}, stream=stream)
        try:
            response = asyncio.run(runtime.expert_agents.route(request, list(tail), 'r'))
        except DomainError as error:
            return error.code, error.message
        return response.status_code, json.loads(response.body)['data']

    def message(self, runtime, key='key-00000001'):
        return self.post(runtime, 'sessions', self.session, 'chat', 'messages', body={'text': 'hello', 'idempotency_key': key})

    def in_flight(self, runtime, point):
        """A message held at ``point``, on a thread of its own; ``answer`` gets what it was answered."""
        self.hosts.hold, answer = point, []
        thread = threading.Thread(target=lambda: answer.append(self.message(runtime)), name='expert-message', daemon=True)
        thread.start()
        self.until(lambda: self.hosts.entered.is_set() or answer, 'the message did nothing')
        self.assertEqual(answer, [])
        self.addCleanup(thread.join, LIMIT)
        self.addCleanup(self.hosts.release.set)
        return thread, answer

    def done(self):
        """Everything a request can have done: running hosts, the messages each got, and the session's keys in the database file."""
        connection = sqlite3.connect(f'file:{self.paths.database}?mode=ro', uri=True)
        try:
            keys = connection.execute("SELECT count(*) FROM credentials WHERE metadata_json LIKE ?", (f'%{self.session}%',)).fetchone()[0]
        finally:
            connection.close()
        return len(self.launcher.hosts), self.sent(), keys

    def sent(self):
        return [len(host.held.sent) for host in self.launcher.hosts.values()]


class ExpertStopTests(ExpertCase):
    FOLDER = base.EXAMPLE

    def waited_for(self, point):
        """A message held at ``point`` while the service stops; afterwards the next service goes on with the same session."""
        runtime = self.serve()
        thread, answer = self.in_flight(runtime, point)
        stopping = base.Stopping(runtime)
        self.assertTrue(stopping.waiting.wait(LIMIT))
        stopping.thread.join(.5)
        self.assertTrue(stopping.thread.is_alive(), 'the stop did not wait for the request in flight')
        before = self.done()
        self.assertEqual(self.message(runtime, 'key-00000002'), WRITES_PAUSED)
        self.assertEqual(self.done(), before)
        self.hosts.release.set()
        stopping.thread.join(LIMIT)
        self.assertFalse(stopping.thread.is_alive())
        self.assertIsNone(stopping.error)
        self.assertTrue(stopping.report.clean)
        at_the_stop = self.done()
        thread.join(LIMIT)
        self.assertEqual((answer[0][0], answer[0][1]['created']), (200, True))
        self.assertEqual((at_the_stop, self.done()), ((1, [1], 1), (1, [1], 1)))
        self.assertTrue(runtime.stop().clean)
        # The host outlives the service, as an agent's does, and the next service uses it: no second host and no new key.
        second = self.serve()
        status, data = self.message(second, 'key-00000003')
        self.assertEqual((status, data['created'], self.done()), (200, False, (1, [2], 1)))
        self.assertTrue(second.stop().clean)

    def test_an_open_held_before_its_key_is_written_is_waited_for(self):
        self.waited_for('key')

    def test_an_open_held_before_its_host_is_started_is_waited_for(self):
        self.waited_for('host')

    def test_a_message_held_at_its_host_is_waited_for(self):
        self.waited_for('message')

    def test_an_open_past_the_limit_leaves_the_stop_incomplete_and_the_instance_held_until_a_later_stop(self):
        first = self.serve()
        thread, answer = self.in_flight(first, 'key')
        chat, limits = first.native_chat, []
        bounded = chat.stop_observer

        def short(timeout):
            limits.append(timeout)
            bounded(.3)
        chat.stop_observer = short
        with self.assertRaises(ShutdownIncomplete) as raised:
            first.stop()
        report = raised.exception.report
        failed = dict(report.failed)
        self.assertEqual((limits, list(failed)[0]), ([20], 'native_chat'))
        self.assertIn('expert-request', failed['native_chat'])
        self.assertEqual((report.clean, report.database_closed, report.ownership_released), (False, False, False))
        with self.assertRaises(DomainError) as refused:
            self.boot()                                                  # the instance still belongs to the first
        self.assertEqual(refused.exception.code, 'instance_in_use')
        self.hosts.release.set()
        chat.stop_observer = bounded
        self.assertTrue(first.stop().clean)
        self.assertEqual(self.done(), (1, [1], 1))                       # written while the database was still open
        thread.join(LIMIT)
        self.assertEqual(answer[0][0], 200)
        second = self.serve()
        self.assertEqual((self.message(second, 'key-00000002')[0], self.done()), (200, (1, [2], 1)))
        self.assertTrue(second.stop().clean)


class ExpertBackupTests(ExpertCase):
    FOLDER = base.EXAMPLE
    quiescer, backup_wait = base.BackupWindowTests.quiescer, base.BackupWindowTests.backup_wait
    refused, gate, writes = base.BackupWindowTests.refused, base.BackupWindowTests.gate, base.BackupWindowTests.writes

    def test_an_open_in_flight_refuses_the_window_before_anything_is_stopped_and_the_next_try_makes_it(self):
        runtime = self.quiescer(self.serve())
        gate = self.gate(runtime)
        thread, answer = self.in_flight(runtime, 'host')
        limits = self.backup_wait(runtime, expire=True)
        self.refused(runtime, 'sessions_opening', base.OPENING)
        self.assertTrue(19 < limits[0] <= 20, limits)
        self.refused(runtime, 'sessions_opening', base.OPENING, look_first=True)          # the next try, still in flight
        self.assertEqual((self.drain.call_count, self.gate(runtime)), (0, gate))
        self.assertEqual((runtime.application.writer_admission.refusing, runtime.native_chat.session_work.held), (False, False))
        self.writes(runtime)
        self.hosts.release.set()
        thread.join(LIMIT)
        self.assertEqual(answer[0][0], 200)
        with runtime.recovery_quiescence(timeout=60, look_first=True):
            pass
        self.assertEqual(self.message(runtime, 'key-00000002')[0], 200)

    def test_an_expert_that_works_goes_on_through_the_window_and_a_message_in_it_does_nothing(self):
        runtime = self.quiescer(self.serve())
        self.assertEqual(self.message(runtime)[0], 200)
        host = next(iter(self.launcher.hosts.values()))
        host.held.status_reply = {'inflight': True}                      # its turn runs
        before = self.done()
        with runtime.recovery_quiescence(timeout=60):
            self.assertTrue(runtime.expert_agents.runtime.status(self.session)['turn_running'])
            self.assertEqual(self.message(runtime, 'key-00000002'), WRITES_PAUSED)
            self.assertEqual((self.done(), host.held.closed), (before, False))
        self.assertEqual((self.message(runtime, 'key-00000002')[0], self.done()), (200, (1, [2], 1)))


if __name__ == '__main__':
    unittest.main()
