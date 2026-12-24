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

from private_thread_runtime import build_runtime, fire_due, with_schedules
from test_schedules_tools import HostPolicyBridge
from test_workflow_runs import RunCase

NOW = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc)


class WatcherReceivesNothingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = with_schedules(build_runtime(Path(directory.name)))
        self.addCleanup(runtime.database.close)
        runtime.require_authority = lambda: None
        self.now = NOW
        runtime.reminders.clock = lambda: self.now
        runtime.schedules.clock = lambda: self.now        # the schedule tools judge "in the future" by the same clock
        self.contexts = {ctx.principal_id: ctx for ctx in (runtime.owner, runtime.coordinator, runtime.worker)}
        runtime.application.policy.context_for = lambda agent, **_: self.contexts[agent]
        resolver = NS(runtime_context=lambda principal, **_: self.contexts[principal.id])
        self.inbox = InboxService(runtime.application, NS(), resolver=resolver).register()
        runtime.application.inbox = self.inbox
        self.woken, self.reminded, self.extended = [], [], []
        opener = NS(offered=lambda agent: True, wake=lambda profile, source: self.woken.append(profile['agent_id']) or 'waking')
        self.nudges = NudgeBackend(runtime, InboxNudges(runtime.database, HostVisibility(self.inbox)), None, None, None,
                                   lambda agent: nullcontext(), opener=opener)
        self.worker = runtime.coordinator.principal_id        # the only agent that still receives reminders: Ordubashy
        self.watcher = self.agent('watcher-to-be')

    def agent(self, name):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': name})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': identity, 'principal_id': identity, 'name': name, 'workspace': '/' + name, 'status': 'active',
                'profile_json': {'name': name, 'status': 'active', 'role': {'id': 'learning-applier'}, 'runtime': 'claude-code',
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
        schedule = self.ok('schedules_message_set', {'shape': 'reminder', 'target': 'agent', 'text': 'Look again',
                                                     'recipient_id': recipient,
                                                     'when': {'kind': 'once', 'at': (NOW + timedelta(hours=1)).isoformat()}})['schedule']
        return {'reminder_id': schedule['id'], 'revision': schedule['revision']}

    def reconcile(self, after):
        """Time passes: the engine claims what is due, then the reminder pass publishes the occurrences."""
        self.now = NOW + after
        fire_due(self.runtime, self.now)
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
        self.refused('schedules_message_set', {'shape': 'reminder', 'target': 'agent', 'text': 'Look', 'recipient_id': self.watcher,
                                               'when': {'kind': 'once', 'at': (NOW + timedelta(hours=1)).isoformat()}})
        self.assertEqual(self.rows('SELECT id FROM reminders'), [])

    def test_changing_a_reminders_recipient_to_the_watcher_is_refused(self):
        self.make_watcher()
        reminder = self.remind(self.worker)
        self.refused('schedules_message_set', {'shape': 'reminder', 'target': 'agent', 'schedule_id': reminder['reminder_id'],
                                               'expected_revision': reminder['revision'], 'recipient_id': self.watcher,
                                               'when': {'kind': 'once', 'at': (NOW + timedelta(hours=1)).isoformat()}})
        self.assertEqual(self.rows('SELECT recipient_id FROM reminders'), [{'recipient_id': self.worker}])

    def test_a_message_to_the_watcher_is_refused(self):
        self.make_watcher()
        self.refused('agents_message_send', {'to_agent_id': self.watcher, 'message': 'Hello'}, self.runtime.coordinator)
        self.assertEqual(self.rows('SELECT id FROM agent_messages'), [])

    def test_agents_message_recipients_leaves_the_watcher_out(self):
        self.make_watcher()
        listed = self.ok('agents_message_recipients', {'scope': 'global'}, self.runtime.coordinator)['items']
        found = {item['agent_id'] for item in listed}
        self.assertNotIn(self.watcher, found)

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
        read = self.ok('schedules_get', {'schedule_id': reminder['reminder_id']})['schedule']['reminder']
        self.assertEqual((read['due'], read['notification_delivery']),
                         (True, {'state': 'undelivered', 'reason': WATCHER_REFUSAL}))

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


class WatcherReceivesNoScheduledMessageTests(RunCase):
    """The Watcher never receives a scheduled message: not by naming it, not by "everyone", not from a schedule saved before."""

    def setUp(self):
        super().setUp()
        contexts = {c.principal_id: c for c in (self.owner_ctx, self.lead_ctx, self.permanent, self.other, self.applier)}
        self.runtime.require_authority = lambda: None
        # The real inbox, so the real direct-message contact rules (the Watcher refusal among them) decide who may be addressed.
        resolver = NS(runtime_context=lambda principal, **_: contexts[principal.id])
        self.runtime.inbox = InboxService(self.runtime.application, NS(), resolver=resolver).register()
        self.runtime.broadcasts = Broadcasts(self.runtime.inbox, clock=lambda: self.now).register()
        self.policy = HostPolicyBridge(self.runtime, contexts)
        self.policy.add(self.lead_ctx, 'ordubashy')
        self.policy.add(self.other, 'session')
        self.runtime.application.policy = self.policy
        self.runtime.schedule_engine = self.schedule_engine
        self.watcher = new_id()
        contexts[self.watcher] = InvocationContext(Principal(self.watcher, 'agent'), source='mcp', profile_revision=1,
                                                   global_capabilities={'read_global_context'})
        with self.runtime.database.transaction() as uow:
            uow.repository('principals').insert({'id': self.watcher, 'kind': 'agent', 'display_name': 'watcher'})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': self.watcher, 'principal_id': self.watcher, 'name': 'watcher', 'workspace': '/watcher',
                'status': 'active', 'profile_json': {
                    'name': 'watcher', 'status': 'active', 'role': {'id': 'watcher'}, 'runtime': 'claude-code',
                    'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})

    def definition(self, *recipients, **extra):
        return {'shape': 'broadcast', 'name': 'News', 'message': 'Read this', 'recipients': list(recipients),
                'when': {'kind': 'once', 'at': (self.now + timedelta(hours=1)).isoformat()}, **extra}

    def rows(self, sql, *values):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute(sql, values)]

    def deliver_due(self):
        """The engine claims the due schedule; the dispatcher then works through the pending deliveries."""
        self.schedule_engine.tick()          # a new schedule gets its first slot
        self.now = self.now + timedelta(hours=2)
        self.schedule_engine.tick()
        dispatcher = BroadcastDispatcher(self.runtime, self.runtime.broadcasts, clock=lambda: self.now)
        while dispatcher.tick() is not None:
            pass

    def test_a_schedule_to_all_agents_leaves_the_watcher_out_and_still_reaches_another(self):
        # After the workers' retirement the agents a scheduled message can reach are Ordubashy himself and whoever the
        # recipient list offers him; the Watcher is never among them.
        lead = self.lead_ctx.principal_id
        listed = self.ok('agents_message_recipients', {'scope': 'global'}, ctx=self.lead_ctx)['items']
        everyone = [item['agent_id'] for item in listed]
        self.assertNotIn(self.watcher, everyone)
        self.ok('schedules_message_set', self.definition(*dict.fromkeys([lead, *everyone])), ctx=self.lead_ctx)
        self.deliver_due()
        self.assertEqual({row['state'] for row in self.rows(
            'SELECT state FROM broadcast_deliveries WHERE recipient_id=?', lead)}, {'delivered'})
        self.assertEqual(self.rows('SELECT * FROM inbox_deliveries WHERE agent_id=?', self.watcher), [])

    def test_a_schedule_naming_the_watcher_is_refused(self):
        result = self.call('schedules_message_set', self.definition(self.lead_ctx.principal_id, self.watcher), ctx=self.lead_ctx)
        self.assertEqual((result.status, result.error and result.error['message']), ('error', WATCHER_REFUSAL))
        self.assertEqual(self.rows('SELECT id FROM broadcasts'), [])
        self.assertEqual(self.rows("SELECT id FROM schedules WHERE action_kind='message'"), [])

    def test_a_saved_schedule_does_not_deliver_to_the_watcher_and_says_so(self):
        # A schedule saved while the agent still had another (addressable) role; the tool would now refuse it, so it is a fixture.
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id','ordubashy') "
                                   "WHERE agent_id=?", (self.watcher,))
        self.ok('schedules_message_set', self.definition(self.watcher), ctx=self.lead_ctx)
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id','watcher') "
                                   "WHERE agent_id=?", (self.watcher,))
        self.deliver_due()
        self.assertEqual(self.rows('SELECT state,detail FROM broadcast_deliveries'),
                         [{'state': 'denied', 'detail': WATCHER_REFUSAL}])
        self.assertEqual(self.rows('SELECT * FROM inbox_deliveries WHERE agent_id=?', self.watcher), [])


if __name__ == '__main__':
    unittest.main()
