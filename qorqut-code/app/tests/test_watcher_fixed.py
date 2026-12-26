"""The Watcher as a fixed session: no agent changes it, the owner's screen reads its row and its conversation takes no
write, and Turn on is the one change made from that screen."""
from contextlib import nullcontext
from datetime import datetime, timezone
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.records import public_ids

from qorqut.agents.operations import AgentOperations
from qorqut.agents.roles import WATCHER_FIXED
from qorqut.domains.settings_tools import SettingsTools
from qorqut.domains.tasks.ports import HostAssignees
from qorqut.extension_operations import ExtensionOperations
from qorqut.managed_runtime import mode
from qorqut.native_chat.chat import NativeChat
from qorqut.native_chat.opener import SessionOpener
from qorqut.native_chat.session_work import SessionWork
from qorqut.sessions.view import sessions_view
from qorqut.watcher.runs import Runs

from test_experience import ExperienceCase

try:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    SERVICE = True
except ImportError:  # the service extras are not installed
    SERVICE = False


NOW = datetime(2026, 11, 22, 3, 0, 30, tzinfo=timezone.utc)


class FixedCase(ExperienceCase):
    """The private-thread test runtime with the Watcher added. Holds no test of its own."""

    def setUp(self):
        super().setUp()
        watcher = self.agent('watcher', 'Watcher')
        self.agent_id = watcher.principal_id
        contexts = {ctx.principal_id: ctx for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker, watcher)}
        self.runtime.application.policy.context_for = lambda agent, **_: contexts[agent]
        self.watcher_runs = Runs(self.runtime, clock=lambda: NOW, spawn=lambda target, *args: target(*args), environ={},
                                 zone='UTC')
        self.runtime.watcher = NS(runs=self.watcher_runs)
        self.sessions = SessionOpener(self.runtime, managed_of=lambda: None, probe=None, registry=None, locks=None, wake=None,
                                      adopt=None, limits=lambda: (45.0, 0.0, 600.0))

    def desired(self, state, agent_id=None):
        """The agent has had a session and is left in ``state``."""
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                'INSERT INTO native_session_owners(agent_id,consumer_id,binding_json,generation,desired_state) '
                "VALUES(?,'consumer','{\"runtime\":\"claude-code\"}',1,?) "
                'ON CONFLICT(agent_id) DO UPDATE SET desired_state=excluded.desired_state', (agent_id or self.agent_id, state))


class LockTest(FixedCase):
    def test_no_agent_changes_its_options_whichever_id_it_names(self):
        tools = SettingsTools(self.runtime, environment={}.get).register()
        with self.runtime.database.transaction() as uow:
            public = public_ids.public_id(uow.connection, 'record', self.agent_id)
        options = lambda agent_id: {'setting': 'agent_options', 'value': {'agent_id': agent_id, 'model': 'opus'}}  # noqa: E731
        with patch('qorqut.native_chat.launch_options.change', return_value={}) as writer:
            for identity in (self.agent_id, public):
                self.refused('settings_set', options(identity), ctx=self.runtime.coordinator, code='forbidden',
                             says=WATCHER_FIXED)
            # The change is made in ``external``, which refuses by itself.
            with self.assertRaises(DomainError) as caught:
                tools.external(self.runtime.coordinator, NS(arguments=options(self.agent_id), payload_hash='x'))
            self.assertEqual(caught.exception.code, 'forbidden')
            writer.assert_not_called()
            self.ok('settings_set', options(self.worker), ctx=self.runtime.coordinator)
            writer.assert_called_once()

    def test_no_agent_switches_its_extensions_and_the_owner_does(self):
        switched = []
        extensions = NS(check_switch=lambda *a, **k: None, is_on=lambda *a, **k: False,
                        switch=lambda extension, agent_id, on, uow: switched.append((agent_id, on)) or on)
        operations = ExtensionOperations(extensions, runtime=self.runtime)
        operations.register(self.runtime.registry)
        for on in (True, False):
            args = {'extension': 'openrouter', 'agent_id': self.agent_id, 'on': on}
            self.refused('extensions_switch', args, ctx=self.runtime.coordinator, code='forbidden', says=WATCHER_FIXED)
            with self.runtime.database.transaction() as uow, self.assertRaises(DomainError):
                operations.apply(self.runtime.coordinator, NS(arguments=args), uow)
            self.assertEqual(switched, [])
        self.ok('extensions_switch', args, ctx=self.runtime.owner)
        self.assertEqual(switched, [(self.agent_id, False)])

    def test_no_agent_gives_it_a_task_or_edits_its_profile(self):
        rules = HostAssignees()
        with self.runtime.database.read() as uow:
            for refuses in (rules.owner_directed, rules.worker_excluded):
                self.assertTrue(refuses(self.runtime.coordinator, self.agent_id, uow))
                self.assertFalse(refuses(self.runtime.owner, self.agent_id, uow))
                self.assertFalse(refuses(self.runtime.coordinator, self.worker, uow))
            # Already refused to every agent: agents_update, agents_deactivate, permissions_set and the plugin switches.
            with self.assertRaises(DomainError) as caught:
                AgentOperations._require_owner(self.runtime.coordinator, self.agent_id, uow)
            self.assertEqual(caught.exception.code, 'forbidden')


class RowTest(FixedCase):
    def watcher_row(self):
        return sessions_view(self.runtime, 'active')['watcher']

    def run_row(self, state, slot, finished_at=None, result=None):
        identity, open_run = new_id(), state in ('queued', 'running')
        with self.runtime.database.transaction() as uow:
            uow.repository('watcher_runs').insert({
                'id': identity, 'state': state, 'slot': slot, 'window_start': slot, 'window_end': slot,
                'agent_id': None if state == 'queued' else self.agent_id, 'conversation_id': None, 'attempts': 0,
                'queued_at': slot, 'started_at': None if state == 'queued' else slot, 'seen_at': None,
                'finished_at': None if open_run else finished_at, 'result_json': result})
        return identity

    def test_the_row_of_a_watcher_between_runs_and_its_last_run(self):
        self.assertEqual(self.watcher_row(), {'id': self.agent_id, 'title': 'Watcher', 'state': 'waiting',
                                              'can_turn_on': False, 'next_run_at': '2026-11-22T04:00:00Z', 'last_run': None})
        self.run_row('done', '2026-11-21T20:00:00.000000Z', '2026-11-21T20:05:00.000000Z', {'item_count': 3})
        self.assertEqual(self.watcher_row()['last_run'],
                         {'state': 'done', 'finished_at': '2026-11-21T20:05:00.000000Z', 'items': 3})
        self.run_row('abandoned', '2026-11-22T00:00:00.000000Z', '2026-11-22T00:30:00.000000Z', {'reason': 'idle'})
        self.assertEqual(self.watcher_row()['last_run'],
                         {'state': 'abandoned', 'finished_at': '2026-11-22T00:30:00.000000Z', 'items': 0})

    def test_the_state_says_what_happens_next(self):
        def state():
            row = self.watcher_row()
            return row['state'], row['can_turn_on'], row['next_run_at'] is None

        clients = patch('qorqut.account_state.clients_view', return_value={'claude': {'installed': True, 'signed_in': True}})
        status = clients.start()
        self.addCleanup(clients.stop)
        self.run_row('queued', '2026-11-22T00:00:00.000000Z')
        self.assertEqual(state(), ('queued', False, True))
        status.return_value = {'claude': {'installed': True, 'signed_in': False}, 'codex': {'installed': False}}
        self.assertEqual(state(), ('no_client', False, True))
        status.return_value = {}                                       # a status that cannot be read says nothing
        self.desired('paused')
        self.assertEqual(state(), ('queued', False, True))
        self.desired('stopped')                                        # a queued run does not start
        self.assertEqual(state(), ('off', True, True))
        self.desired('running')
        mode.commit(self.runtime.paths, mode.TERMINAL)
        self.assertEqual(state(), ('off', False, True))
        mode.commit(self.runtime.paths, mode.MANAGED)
        self.watcher_runs._environ = {'QORQUT_WATCHER_AT': 'off'}
        self.assertEqual(state(), ('off', False, True))
        self.run_row('running', '2026-11-22T02:00:00.000000Z')
        self.assertEqual(state(), ('running', False, True))

    def test_no_watcher_no_row(self):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET status='inactive' WHERE agent_id=?", (self.agent_id,))
        self.assertIsNone(self.watcher_row())


@unittest.skipUnless(SERVICE, 'the service extras are not installed')
class OwnerRoutesTest(FixedCase):
    def setUp(self):
        super().setUp()
        from qorqut.transport.http import HTTPAPI
        self.woken = []
        chat = NativeChat.__new__(NativeChat)
        chat.runtime, chat.opener, chat.session_work = self.runtime, self.sessions, SessionWork()
        chat.arbiter = NS(locks=lambda agent_id: nullcontext())
        chat.backend = NS(wake=lambda: self.woken.append(True))
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = NS(database=self.runtime.database, require_authority=lambda: None, native_chat=chat,
                         paths=self.runtime.paths)
        api.authentication = NS(installation_owner=lambda: (NS(id=self.owner, display_name='Owner'),))
        api.origins = NS(validate=lambda request, mutation=False: None)
        api.statuses, api.owner_routes = {}, {}
        api.route_counters = NS(record=lambda *args, **options: None)
        api.context = lambda actor, slug=None, owner=False: (NS(principal_kind='human', principal_id=self.owner), None)

        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route('/api/{path:path}', handler, methods=['GET', 'POST'])]))
        self.addCleanup(self.client.close)

    def post(self, agent_id, tail):
        response = self.client.post(f'/api/root/agents/{agent_id}/chat/{tail}', content=json.dumps({}),
                                    headers={'Content-Type': 'application/json'})
        body = response.json()
        return response.status_code, body['data'] if response.status_code == 200 else body['error']['code']

    def test_turn_on_changes_only_a_stopped_watcher(self):
        self.desired('stopped')
        self.assertEqual(self.post(self.agent_id, 'turn-on'), (200, {'turned_on': True}))
        self.assertEqual(self.sessions.desired(self.agent_id), 'running')
        self.assertEqual(self.post(self.agent_id, 'turn-on'), (200, {'turned_on': False}))
        self.assertTrue(self.woken)
        self.desired('paused')
        self.assertEqual(self.post(self.agent_id, 'turn-on'), (200, {'turned_on': False}))
        self.assertEqual(self.sessions.desired(self.agent_id), 'paused')
        self.desired('stopped', self.lead)
        self.assertEqual(self.post(self.lead, 'turn-on'), (403, 'forbidden'))
        self.assertEqual(self.sessions.desired(self.lead), 'stopped')

    def test_its_conversation_takes_no_write_and_its_options_still_save(self):
        for tail in ('messages', 'attachments', 'answer', 'compact', 'clear', 'select'):
            self.assertEqual(self.post(self.agent_id, tail), (403, 'session_read_only'), tail)
        # Another agent's message is judged as before.
        self.assertEqual(self.post(self.lead, 'messages'), (422, 'validation_error'))
        with patch('qorqut.native_chat.launch_options.change', return_value={'model': 'opus'}):
            self.assertEqual(self.post(self.agent_id, 'options'), (200, {'model': 'opus'}))


if __name__ == '__main__':
    unittest.main()
