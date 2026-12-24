"""No inbox event, reminder or message wakes or reaches the Watcher; every other agent is served as before.

A reminder and event "from before" are made while the agent still holds another role, which is then changed to ``watcher``."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal, new_id, plain
from qorqut_operations.inbox_nudges import InboxNudges

from qorqut.agents.roles import WATCHER_REFUSAL
from qorqut.inbox.broadcasts import BroadcastDispatcher, Broadcasts
from qorqut.inbox.service import InboxService
from qorqut.native_chat import store
from qorqut.native_chat.nudges import HostVisibility, NudgeBackend

from private_thread_runtime import build_runtime

NOW = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc)


class WatcherReceivesNothingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        runtime.require_authority = lambda: None
        self.now = NOW
        runtime.reminders.clock = lambda: self.now
        self.contexts = {ctx.principal_id: ctx for ctx in (runtime.owner, runtime.coordinator, runtime.worker)}
        runtime.application.policy.context_for = lambda agent, **_: self.contexts[agent]
        resolver = NS(runtime_context=lambda principal, **_: self.contexts[principal.id])
        self.inbox = InboxService(runtime.application, NS(), resolver=resolver).register()
        runtime.application.inbox = self.inbox
        self.woken, self.reminded, self.extended = [], [], []
        opener = NS(offered=lambda agent: True, wake=lambda profile, source: self.woken.append(profile['agent_id']) or 'waking')
        self.nudges = NudgeBackend(runtime, InboxNudges(runtime.database, HostVisibility(self.inbox)), None, None, None,
                                   lambda agent: nullcontext(), opener=opener)
        self.worker = runtime.worker.principal_id
        self.watcher = self.agent('watcher-to-be')

    def agent(self, name):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': name})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': identity, 'principal_id': identity, 'name': name, 'workspace': '/' + name, 'status': 'active',
                'profile_json': {'name': name, 'status': 'active', 'role': {'id': 'global-worker'}, 'runtime': 'claude-code',
                                 'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
        self.contexts[identity] = InvocationContext(Principal(identity, 'agent'), source='mcp', profile_revision=1,
                                                    global_capabilities={'read_global_context'})
        return identity

    def make_watcher(self):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id','watcher') "
                                   "WHERE agent_id=?", (self.watcher,))

    def call(self, operation, args, ctx=None):
        return self.runtime.application.invoke(ctx or self.runtime.owner, operation, args,
                                               InvocationOptions(idempotency_key=new_id()))

    def ok(self, operation, args, ctx=None):
        result = self.call(operation, args, ctx)
        self.assertEqual(result.status, 'ok', result.error and plain(result.error))
        return plain(result.data)

    def refused(self, operation, args, ctx=None):
        result = self.call(operation, args, ctx)
        self.assertEqual((result.status, result.error and result.error['message']), ('error', WATCHER_REFUSAL))

    def remind(self, recipient):
        return self.ok('reminders_create', {'text': 'Look again', 'recipient_id': recipient,
                                            'at': (NOW + timedelta(hours=1)).isoformat()})['reminder']

    def reconcile(self, after):
        self.now = NOW + after
        with self.runtime.database.transaction() as uow:
            self.runtime.reminders.reconcile(uow)

    def rows(self, sql, *values):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute(sql, values)]

    def pending_reminder_events(self):
        """The same pending reminder event for the worker and for the agent that then becomes the Watcher."""
        for recipient in (self.worker, self.watcher):
            self.remind(recipient)
        self.reconcile(timedelta(hours=2))
        for agent in (self.worker, self.watcher):
            self.assertEqual([item['source_type'] for item in self.ok('inbox_list', {}, self.contexts[agent])['items']],
                             ['reminders'])
        self.make_watcher()

    def nudge_pass(self):
        """One whole pass of the backend over the worker and the Watcher, with an attention and an extension duty that note
        whom they are asked about."""
        self.runtime.attention_runtime = NS(send_due=lambda profile: self.reminded.append(profile['agent_id']))
        self.nudges.timed = NS(send_due=lambda profile: self.extended.append(profile['agent_id']))
        stored = store.observed_agents

        def observed(conn, paths):
            return [profile for profile in stored(conn, None) if profile['agent_id'] in (self.worker, self.watcher)]
        with patch.object(self.runtime.application, 'writer_admission', NS(writer=nullcontext)), \
                patch.object(store, 'observed_agents', observed):
            self.nudges.run_once()

    def test_a_pending_reminder_event_does_not_wake_an_idle_watcher_and_sends_no_notice(self):
        self.pending_reminder_events()
        self.nudge_pass()
        self.assertNotIn(self.watcher, self.woken)
        self.assertEqual(self.rows('SELECT * FROM inbox_nudge_attempts WHERE agent_id=?', self.watcher), [])

    def test_another_agent_in_the_same_state_is_still_woken(self):
        self.pending_reminder_events()
        self.nudge_pass()
        self.assertEqual(self.woken, [self.worker])

    def test_an_attention_reminder_and_an_extension_nudge_do_not_open_the_watcher(self):
        self.make_watcher()
        self.nudge_pass()
        self.assertEqual((self.reminded, self.extended), ([self.worker], [self.worker]))

    def test_the_owner_still_sees_the_pending_row_and_the_watchers_own_inbox_list_is_empty(self):
        self.pending_reminder_events()
        self.assertEqual(self.ok('inbox_list', {}, self.contexts[self.watcher])['items'], [])
        self.inbox.resolver.invocation_context = lambda principal: self.contexts[principal.id]
        seen = self.inbox.owner_snapshot(self.runtime.owner, self.watcher)['items']
        self.assertEqual([item['source_type'] for item in seen], ['reminders'])
        pending = self.rows('SELECT acknowledged_at FROM inbox_deliveries WHERE agent_id=?', self.watcher)
        self.assertEqual(pending, [{'acknowledged_at': None}])

    def test_a_new_reminder_for_the_watcher_is_refused(self):
        self.make_watcher()
        self.refused('reminders_create', {'text': 'Look', 'recipient_id': self.watcher,
                                          'at': (NOW + timedelta(hours=1)).isoformat()})
        self.assertEqual(self.rows('SELECT id FROM reminders'), [])

    def test_changing_a_reminders_recipient_to_the_watcher_is_refused(self):
        self.make_watcher()
        reminder = self.remind(self.worker)
        self.refused('reminders_update', {'reminder_id': reminder['reminder_id'], 'revision': reminder['revision'],
                                          'recipient_id': self.watcher})
        self.assertEqual(self.rows('SELECT recipient_id FROM reminders'), [{'recipient_id': self.worker}])

    def test_a_message_to_the_watcher_is_refused(self):
        self.make_watcher()
        self.refused('agents_message_send', {'to_agent_id': self.watcher, 'message': 'Hello'}, self.runtime.coordinator)
        self.assertEqual(self.rows('SELECT id FROM agent_messages'), [])

    def test_agents_message_recipients_leaves_the_watcher_out(self):
        self.make_watcher()
        listed = self.ok('agents_message_recipients', {'scope': 'global'}, self.runtime.coordinator)['items']
        found = {item['agent_id'] for item in listed}
        self.assertEqual((self.worker in found, self.watcher in found), (True, False))

    def broadcasts(self):
        Broadcasts(self.inbox, clock=lambda: NOW).register()

    def definition(self, *recipients):
        return {'name': 'News', 'delivery': 'inbox', 'message': 'Read this', 'recipients': list(recipients),
                'timing': {'kind': 'once', 'at': (NOW + timedelta(hours=1)).isoformat()}}

    def test_a_broadcast_to_all_agents_leaves_the_watcher_out_and_still_reaches_another(self):
        self.broadcasts()
        self.make_watcher()
        listed = self.ok('broadcast_recipients', {'scope': 'global'})['items']
        everyone = [item['agent_id'] for item in listed]
        self.assertEqual((self.worker in everyone, self.watcher in everyone), (True, False))
        self.ok('broadcasts_create', {'scope': 'global', 'definition': self.definition(*everyone), 'send_now': True})
        BroadcastDispatcher(self.runtime, Broadcasts(self.inbox), clock=lambda: NOW + timedelta(hours=1)).tick()
        self.assertEqual({row['state'] for row in self.rows('SELECT state FROM broadcast_deliveries WHERE recipient_id=?',
                                                            self.worker)}, {'delivered'})
        self.assertEqual(self.rows('SELECT * FROM inbox_deliveries WHERE agent_id=?', self.watcher), [])

    def test_a_broadcast_naming_the_watcher_is_refused(self):
        self.broadcasts()
        self.make_watcher()
        self.refused('broadcasts_create', {'scope': 'global', 'definition': self.definition(self.worker, self.watcher)})
        self.assertEqual(self.rows('SELECT id FROM broadcasts'), [])

    def test_a_saved_broadcast_does_not_deliver_to_the_watcher_and_says_so(self):
        self.broadcasts()
        self.ok('broadcasts_create', {'scope': 'global', 'definition': self.definition(self.watcher), 'send_now': True})
        self.make_watcher()
        BroadcastDispatcher(self.runtime, Broadcasts(self.inbox), clock=lambda: NOW + timedelta(hours=1)).tick()
        self.assertEqual(self.rows('SELECT state,detail FROM broadcast_deliveries'),
                         [{'state': 'denied', 'detail': WATCHER_REFUSAL}])
        self.assertEqual(self.rows('SELECT * FROM inbox_deliveries WHERE agent_id=?', self.watcher), [])

    def test_an_existing_reminder_that_comes_due_makes_no_event_and_reads_as_undelivered(self):
        reminder = self.remind(self.watcher)
        self.make_watcher()
        for hours in (2, 3):
            self.reconcile(timedelta(hours=hours))
        self.assertEqual(self.rows('SELECT id FROM inbox_events'), [])
        self.assertEqual(self.rows('SELECT close_reason,receipt_json,attempts,retry_at FROM reminder_occurrences'),
                         [{'close_reason': None, 'receipt_json': None, 'attempts': 0, 'retry_at': None}])
        # The default cleanup reminder is not enrolled for the Watcher either: its one reminder is the old one.
        self.assertEqual(len(self.rows('SELECT id FROM reminders WHERE recipient_id=?', self.watcher)), 1)
        read = self.ok('reminders_get', {'reminder_id': reminder['reminder_id']})['reminder']
        self.assertEqual((read['state'], read['notification_delivery']),
                         ('due', {'state': 'undelivered', 'reason': WATCHER_REFUSAL}))

    def test_bootstrap_recovery_during_a_running_watch_still_reaches_its_conversation(self):
        self.make_watcher()
        admitted = []
        self.nudges.arbiter = NS(admit_recovery=lambda agent, key, text, **options: admitted.append((agent, options)) or NS(
            state='submitted', reason=None, input_id='input', binding=None))
        live = {'id': 'session', 'conversation_id': 'conversation'}
        with patch('qorqut.native_chat.nudges.store.live_session', lambda conn, agent: live):
            result = self.nudges.recovery_notice(self.watcher, 'episode', consumer_id='conversation')
        self.assertEqual(result['state'], 'submitted')
        self.assertEqual([(agent, options['expected_binding']) for agent, options in admitted], [(self.watcher, 'session')])


if __name__ == '__main__':
    unittest.main()
