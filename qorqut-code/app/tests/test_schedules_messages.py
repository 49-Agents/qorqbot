"""Message schedule tools, their authority and the removed-tool upgrade path."""
from dataclasses import replace
from datetime import datetime, timedelta
import json
import sqlite3
from types import SimpleNamespace
import unittest

import no_real_clients  # noqa: F401
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id
from qorqut.domains.projects.inventory import Inventory
from qorqut.inbox.broadcasts import Broadcasts
from qorqut.migration.session_schedules import _close_removed_cards
from qorqut.retired_operations import REMOVED, without_removed
from test_schedules_tools import HostPolicyBridge
from test_workflow_runs import RunCase


class MessageScheduleTests(RunCase):
    def setUp(self):
        RunCase.setUp(self)
        self.runtime.inbox.messages = SimpleNamespace(peer=lambda *args: None)
        self.runtime.broadcasts = Broadcasts(self.runtime.inbox, clock=lambda: self.now).register()
        contexts = {c.principal_id: c for c in (self.owner_ctx, self.lead_ctx, self.permanent, self.other, self.applier)}
        self.policy = HostPolicyBridge(self.runtime, contexts)
        self.policy.add(self.lead_ctx, 'ordubashy')
        self.policy.add(self.permanent, 'global-worker')
        self.policy.add(self.other, 'session')
        self.runtime.application.policy = self.policy
        # The operations read the per-kind cursor choice from the engine's handlers.
        self.runtime.schedule_engine = self.schedule_engine
        if self.schedule_engine.handlers.get('message') is None:
            self.schedule_engine.handlers.register('message', SimpleNamespace(keeps_cursor_on_pause=True))

    def definition(self, **extra):
        return {'shape': 'broadcast', 'name': 'Reminder', 'message': 'Check in', 'recipients': [self.lead],
                'when': {'kind': 'interval', 'every': 1, 'unit': 'hours'}, **extra}

    def create(self, ctx=None, **extra):
        return self.ok('schedules_message_set', self.definition(**extra), ctx=ctx or self.lead_ctx)['schedule']

    def test_owner_and_ordubashy_can_set(self):
        for ctx in (self.lead_ctx, self.owner_ctx):
            row = self.create(ctx)
            self.assertEqual((row['kind'], row['status'], row['next_at'], row['last_slot']), ('message', 'active', None, None))

    def test_other_roles_and_session_recipient_are_refused(self):
        for ctx in (self.permanent, self.other):
            self.refused('schedules_message_set', self.definition(), ctx=ctx, code='policy_denied')
        self.refused('schedules_message_set', self.definition(recipients=[self.other.principal_id]), ctx=self.lead_ctx)

    def test_edit_paused_and_ended_refused(self):
        row = self.create()
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=self.lead_ctx)
        current = self.ok('schedules_get', {'schedule_id': row['id']}, ctx=self.lead_ctx)['schedule']
        edited = self.ok('schedules_message_set', self.definition(schedule_id=row['id'], expected_revision=current['revision']), ctx=self.lead_ctx)['schedule']
        self.assertEqual(edited['status'], 'paused')
        self.ok('schedules_remove', {'schedule_id': row['id']}, ctx=self.lead_ctx)
        self.refused('schedules_message_set', self.definition(schedule_id=row['id'], expected_revision=edited['revision']), ctx=self.lead_ctx, code='invalid_transition')

    def test_run_now_preserves_cursor_and_pause_denies_pending(self):
        row = self.create()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE schedules SET next_at='2030-01-01T00:00:00Z',last_slot='2029-12-31T23:00:00Z',occurrence_count=3 WHERE id=?", (row['id'],))
        before = self.ok('schedules_get', {'schedule_id': row['id']}, ctx=self.owner_ctx)['schedule']
        self.ok('schedules_run_now', {'schedule_id': row['id']}, ctx=self.owner_ctx)
        after = self.ok('schedules_get', {'schedule_id': row['id']}, ctx=self.owner_ctx)['schedule']
        for key in ('next_at', 'last_slot', 'occurrence_count', 'status'):
            self.assertEqual(before[key], after[key])
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=self.owner_ctx)
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT state FROM broadcast_deliveries WHERE broadcast_id=?', (row['id'],)).fetchone()[0], 'denied')

    def test_manual_delivery_while_paused_survives_resume_and_is_delivered(self):
        from qorqut_operations.inbox.dispatch import BroadcastDispatch
        row = self.create()
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=self.lead_ctx)
        sent = self.ok('schedules_run_now', {'schedule_id': row['id']}, ctx=self.lead_ctx)
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': False}, ctx=self.lead_ctx)
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT state FROM broadcast_deliveries WHERE broadcast_id=?', (row['id'],)).fetchone()[0], 'pending')
        dispatcher = BroadcastDispatch(self.runtime.application, self.runtime.database, self.runtime.broadcasts,
            require_authority=lambda: None,
            stopping=lambda: False, schedule_state=lambda uow, identity: uow.connection.execute(
                'SELECT status FROM schedules WHERE id=?', (identity,)).fetchone()[0], clock=lambda: self.now)
        dispatcher._deliver(row['id'], sent['occurrence'])
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT state FROM broadcast_deliveries WHERE broadcast_id=?', (row['id'],)).fetchone()[0], 'delivered')

    def test_resume_refuses_exhausted_and_past_once(self):
        row = self.create(max_occurrences=1)
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE schedules SET status='paused',occurrence_count=1 WHERE id=?", (row['id'],))
        self.refused('schedules_pause', {'schedule_id': row['id'], 'paused': False}, ctx=self.owner_ctx, code='limit_reached', says='Increase or remove')
        past = self.now.replace(year=self.now.year - 1).isoformat()
        row = self.create(when={'kind': 'once', 'at': past})
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=self.owner_ctx)
        self.refused('schedules_pause', {'schedule_id': row['id'], 'paused': False}, ctx=self.owner_ctx, code='invalid_transition', says='future time')


    def cursor(self, schedule_id):
        row = self.ok('schedules_get', {'schedule_id': schedule_id}, ctx=self.owner_ctx)['schedule']
        return row['next_at'], row['last_slot']

    def set_cursor(self, schedule_id, next_at, last_slot=None):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute('UPDATE schedules SET next_at=?,last_slot=? WHERE id=?', (next_at, last_slot, schedule_id))

    def firing_count(self, schedule_id):
        with self.runtime.database.read() as uow:
            return uow.connection.execute('SELECT COUNT(*) FROM schedule_firings WHERE schedule_id=?', (schedule_id,)).fetchone()[0]

    def test_pause_and_resume_keep_the_message_cursor(self):
        row = self.create()
        self.set_cursor(row['id'], '2030-01-01T10:00:00Z', '2030-01-01T09:00:00Z')
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=self.owner_ctx)
        self.assertEqual(self.cursor(row['id']), ('2030-01-01T10:00:00Z', '2030-01-01T09:00:00Z'))
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': False}, ctx=self.owner_ctx)
        self.assertEqual(self.cursor(row['id']), ('2030-01-01T10:00:00Z', '2030-01-01T09:00:00Z'))

    # The next two drive the real message handler.
    def test_interval_paused_across_a_slot_fires_once_and_keeps_its_phase(self):
        start = self.now
        row = self.create(when={'kind': 'interval', 'every': 1, 'unit': 'hours', 'at': (start + timedelta(minutes=30)).isoformat()})
        self.schedule_engine.tick()
        self.assertEqual(self.firing_count(row['id']), 0)
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=self.owner_ctx)
        self.now = start + timedelta(hours=2)
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': False}, ctx=self.owner_ctx)
        self.schedule_engine.tick()
        self.assertEqual(self.firing_count(row['id']), 1)
        next_at = datetime.fromisoformat(self.cursor(row['id'])[0].replace('Z', '+00:00'))
        self.assertEqual(next_at, start + timedelta(hours=2, minutes=30))

    def test_cron_message_resumed_before_its_slot_does_not_fire_early(self):
        row = self.create(when={'kind': 'cron', 'cron': '0 9 * * *', 'timezone': 'UTC'})
        self.schedule_engine.tick()
        before = self.cursor(row['id'])
        self.assertIsNotNone(before[0])
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=self.owner_ctx)
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': False}, ctx=self.owner_ctx)
        self.schedule_engine.tick()
        self.assertEqual(self.firing_count(row['id']), 0)
        self.assertEqual(self.cursor(row['id']), before)

    # ----- further cases ------------------------------------------------------------------------------------------

    def use_owner_zone(self, name='America/Manaus'):
        for runs in {id(o): o for o in (self.workflows, getattr(self.runtime, 'workflow_runs', None)) if o is not None}.values():
            runs._zone = name

    def stored_when(self, schedule_id):
        found = self.ok('schedules_get', {'schedule_id': schedule_id}, ctx=self.owner_ctx)['schedule']
        return found['when'] if 'when' in found else json.loads(found['when_json'])

    def test_cron_message_without_a_timezone_gets_the_owner_s_zone_on_create_and_edit(self):
        self.use_owner_zone()
        row = self.create(when={'kind': 'cron', 'cron': '0 7 * * *'})
        self.assertEqual(self.stored_when(row['id'])['timezone'], 'America/Manaus')
        edited = self.ok('schedules_message_set', self.definition(
            schedule_id=row['id'], expected_revision=row['revision'], when={'kind': 'cron', 'cron': '0 7 * * *'}),
            ctx=self.lead_ctx)['schedule']
        self.assertEqual(self.stored_when(edited['id'])['timezone'], 'America/Manaus')
        interval = self.create(when={'kind': 'interval', 'every': 2, 'unit': 'hours'})
        self.assertEqual(self.stored_when(interval['id'])['timezone'], 'America/Manaus')

    def make_input_schedule(self):
        row = self.create()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE broadcasts SET delivery='input' WHERE id=?", (row['id'],))
        return row

    def test_run_now_refuses_an_old_input_schedule(self):
        row = self.make_input_schedule()
        self.refused('schedules_run_now', {'schedule_id': row['id']}, ctx=self.owner_ctx, says='scheduled terminal input was removed')
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT COUNT(*) FROM broadcast_deliveries WHERE broadcast_id=?', (row['id'],)).fetchone()[0], 0)

    def test_a_firing_with_no_recipient_left_is_skipped_and_not_counted(self):
        row = self.create()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE broadcasts SET recipients_json=? WHERE id=?",
                                   (json.dumps([{'agent_id': self.other.principal_id, 'project_id': None}]), row['id']))
        self.schedule_engine.tick()
        self.now = self.now + timedelta(hours=2)
        self.schedule_engine.tick()
        with self.runtime.database.read() as uow:
            outcomes = [r[0] for r in uow.connection.execute('SELECT claim_outcome FROM schedule_firings WHERE schedule_id=?', (row['id'],))]
            count = uow.connection.execute('SELECT occurrence_count FROM schedules WHERE id=?', (row['id'],)).fetchone()[0]
            detail = uow.connection.execute('SELECT produced_ref_json FROM schedule_firings WHERE schedule_id=?', (row['id'],)).fetchone()[0]
            deliveries = uow.connection.execute('SELECT COUNT(*) FROM broadcast_deliveries WHERE broadcast_id=?', (row['id'],)).fetchone()[0]
        self.assertTrue(outcomes)
        self.assertEqual(set(outcomes), {'skipped_invalid'})
        self.assertEqual((count, deliveries), (0, 0))
        self.assertIn('no recipients remain', detail)

    def test_a_migrated_project_scoped_row_is_found_by_id(self):
        row = self.create()
        project = '6f1c1c0e-7a43-4c43-9d55-0f0c2b6f9a11'
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) VALUES(?,'pj','/pj','Pj','now','now')", (project,))
            uow.connection.execute("UPDATE schedules SET scope='project', project_id=? WHERE id=?", (project, row['id']))
            uow.connection.execute("UPDATE broadcasts SET project_id=? WHERE id=?", (project, row['id']))
        # The owner's context reaches every project.
        reaching = replace(self.owner_ctx, allowed_project_ids=frozenset({project}))
        got = self.ok('schedules_get', {'schedule_id': row['id']}, ctx=reaching)['schedule']
        self.assertEqual((got['id'], got['project_id']), (row['id'], project))
        # The row is found and managed by id; its pause and removal through scope project are in ProjectScopeTests.
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=reaching)
        self.ok('schedules_run_now', {'schedule_id': row['id']}, ctx=reaching)


class ReminderFixture(RunCase):
    """The reminder shape of ``schedules_message_set`` and the snooze, dismiss, pause and remove tools on reminder schedules."""
    setUp_base, definition, create = MessageScheduleTests.setUp, MessageScheduleTests.definition, MessageScheduleTests.create

    def setUp(self):
        self.setUp_base()
        self.policy.add(self.applier, 'learning-applier')
        # The real reminder service (``runtime.reminders``) is what the tools call; nothing is stubbed.
        self.service = self.runtime.reminders
        self.service.clock = lambda: self.now

    def at(self, hours=2):
        return (self.now + timedelta(hours=hours)).isoformat()

    def fire(self, identity):
        """Let the engine claim the reminder's slot (the engine's first pass stores the slot, the second one fires it)."""
        self.schedule_engine.tick()
        self.now += timedelta(hours=6)
        self.schedule_engine.tick()
        with self.runtime.database.read() as uow:
            occurrence = uow.connection.execute("SELECT current_occurrence_id FROM reminders WHERE id=?", (identity,)).fetchone()[0]
        self.assertIsNotNone(occurrence, 'the reminder did not become due')
        return occurrence

    def reminder(self, **extra):
        return {'shape': 'reminder', 'target': 'agent', 'recipient_id': self.lead, 'text': 'Call the bank',
                'when': {'kind': 'once', 'at': self.at()}, **extra}

    def set(self, ctx=None, **extra):
        return self.ok('schedules_message_set', self.reminder(**extra), ctx=ctx or self.lead_ctx)['schedule']


class ReminderScheduleTests(ReminderFixture):
    def test_a_broadcast_call_without_shape_still_works(self):
        args = {k: v for k, v in self.definition().items() if k != 'shape'}
        row = self.ok('schedules_message_set', args, ctx=self.lead_ctx)['schedule']
        self.assertTrue(row['id'])
        self.assertNotIn('reminder', row)

    """The reminder shape of ``schedules_message_set`` and the snooze, dismiss, pause and remove tools on reminder schedules."""

    def test_owner_and_ordubashy_create_for_the_owner_and_an_agent(self):
        for ctx in (self.lead_ctx, self.owner_ctx):
            for extra in ({}, {'target': 'owner', 'recipient_id': None, 'time_critical': True}):
                args = {key: value for key, value in extra.items() if value is not None}
                body = {key: value for key, value in self.reminder(**args).items() if not (key == 'recipient_id' and 'target' in args)}
                row = self.ok('schedules_message_set', body, ctx=ctx)['schedule']
                self.assertEqual((row['kind'], row['status']), ('message', 'active'))
                self.assertEqual(row['action']['reminder_id'], row['id'])
                self.assertEqual(row['reminder']['text'], 'Call the bank')
        # Each call wrote one reminder row and its one-off schedule row, with the same id.
        with self.runtime.database.read() as uow:
            rows = uow.connection.execute(
                "SELECT s.when_json FROM reminders r JOIN schedules s ON s.id=r.id AND s.action_kind='message'").fetchall()
        self.assertEqual(len(rows), 4)
        self.assertEqual({json.loads(r[0])['kind'] for r in rows}, {'once'})

    def test_a_cron_reminder_and_a_card_free_result(self):
        row = self.set(when={'kind': 'cron', 'cron': '0 9 * * 1-5', 'timezone': 'America/New_York'})
        self.assertEqual(row['when']['kind'], 'cron')
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM signoffs WHERE operation_name LIKE 'schedules_%'").fetchone()[0], 0)

    def test_bad_reminder_arguments_are_refused(self):
        for extra, says in (({'when': {'kind': 'interval', 'every': 1, 'unit': 'hours'}}, 'cron or happens once'),
                            ({'when': {'kind': 'once', 'at': self.at(-1)}}, 'time has passed'),
                            ({'target': 'owner'}, 'no recipient_id'),
                            ({'message': 'No'}, 'does not take'), ({'text': '  '}, 'text')):
            body = {key: value for key, value in self.reminder(**{k: v for k, v in extra.items() if v is not None}).items()
                    if not (key in extra and extra[key] is None)}
            self.refused('schedules_message_set', body, ctx=self.lead_ctx, says=says)
        self.refused('schedules_message_set', {**self.reminder(), 'text': 'x' * 241}, ctx=self.lead_ctx)

    def test_an_agent_reminder_without_a_recipient_is_for_the_calling_agent(self):
        body = {key: value for key, value in self.reminder().items() if key != 'recipient_id'}
        row = self.ok('schedules_message_set', body, ctx=self.lead_ctx)['schedule']
        self.assertEqual((row['reminder']['target'], row['reminder']['recipient_id']), ('agent', self.lead))
        # The owner is not an agent: he must name one.
        self.refused('schedules_message_set', body, ctx=self.owner_ctx, says='recipient_id')
        # An edit that names no recipient keeps the stored one.
        edited = self.ok('schedules_message_set', {**body, 'text': 'Again', 'schedule_id': row['id'], 'expected_revision': row['revision']},
                         ctx=self.lead_ctx)['schedule']
        self.assertEqual(edited['reminder']['recipient_id'], self.lead)
        # The recipient checks (session, Watcher) run on the defaulted caller too: the same _reminder_recipient call as for a named one.

    def test_a_session_cannot_create_a_reminder_for_itself_by_naming_no_recipient(self):
        body = {key: value for key, value in self.reminder().items() if key != 'recipient_id'}
        self.refused('schedules_message_set', body, ctx=self.other, code='policy_denied')        # self.other holds the session role
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM reminders").fetchone()[0], 0)
        # Even past policy the recipient check refuses a session as recipient.
        self.refused('schedules_message_set', {**body, 'recipient_id': self.other.principal_id}, ctx=self.lead_ctx,
                     says='Sessions cannot receive')

    def test_other_roles_and_the_learning_applier_cannot_create_edit_or_cancel(self):
        row = self.set()
        for ctx in (self.permanent, self.other, self.applier):
            self.refused('schedules_message_set', self.reminder(), ctx=ctx, code='policy_denied')
            self.refused('schedules_message_set', {**self.reminder(), 'schedule_id': row['id'], 'expected_revision': row['revision']},
                         ctx=ctx, code='policy_denied')
            self.refused('schedules_remove', {'schedule_id': row['id']}, ctx=ctx, code='policy_denied')
            self.refused('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=ctx, code='policy_denied')

    def test_a_session_or_the_watcher_as_recipient_is_refused(self):
        self.refused('schedules_message_set', self.reminder(recipient_id=self.other.principal_id), ctx=self.lead_ctx,
                     says='Sessions cannot receive')
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id','watcher') WHERE agent_id=?",
                                   (self.permanent.principal_id,))
        self.refused('schedules_message_set', self.reminder(recipient_id=self.permanent.principal_id), ctx=self.lead_ctx, says='Watcher')

    def test_edit_needs_the_current_revision_and_a_reminder(self):
        row = self.set()
        edited = self.ok('schedules_message_set', {**self.reminder(text='Call the bank again'), 'schedule_id': row['id'],
                                                  'expected_revision': row['revision']}, ctx=self.owner_ctx)['schedule']
        self.assertEqual(edited['reminder']['text'], 'Call the bank again')
        self.refused('schedules_message_set', {**self.reminder(), 'schedule_id': row['id'], 'expected_revision': row['revision']},
                     ctx=self.lead_ctx, code='revision_conflict')
        broadcast = self.create()
        self.refused('schedules_message_set', {**self.reminder(), 'schedule_id': broadcast['id'], 'expected_revision': broadcast['revision']},
                     ctx=self.lead_ctx, says='broadcast')

    def test_the_recipient_ordubashy_and_the_owner_snooze_and_dismiss(self):
        for ctx in (self.lead_ctx, self.owner_ctx):
            until = self.at(5)       # the clock moves on at each fire
            row = self.set()
            snoozed = self.ok('schedules_message_snooze', {'reminder_id': row['id'], 'until': until}, ctx=ctx)['schedule']
            self.assertEqual(snoozed['status'], 'active')
            self.fire(row['id'])
            self.ok('schedules_message_dismiss', {'reminder_id': row['id']}, ctx=ctx)
            self.assertEqual(self.ok('schedules_get', {'schedule_id': row['id']}, ctx=self.lead_ctx)['schedule']['status'], 'ended')
        self.refused('schedules_message_snooze', {'reminder_id': self.set()['id'], 'until': self.at(-1)}, ctx=self.lead_ctx, says='future')

    def test_a_late_snooze_names_the_occurrence_it_saw_and_cannot_hide_a_newer_one(self):
        row = self.set(when={'kind': 'cron', 'cron': '0 * * * *', 'timezone': 'UTC'})
        first = self.fire(row['id'])
        self.ok('schedules_message_dismiss', {'reminder_id': row['id'], 'occurrence_id': first}, ctx=self.owner_ctx)
        second = self.fire(row['id'])
        self.assertNotEqual(first, second)
        self.refused('schedules_message_snooze', {'reminder_id': row['id'], 'until': self.at(5), 'occurrence_id': first},
                     ctx=self.owner_ctx, code='invalid_transition')
        with self.runtime.database.read() as uow:
            self.assertIsNone(uow.connection.execute("SELECT close_reason FROM reminder_occurrences WHERE id=?", (second,)).fetchone()[0])
        done = self.ok('schedules_message_snooze', {'reminder_id': row['id'], 'until': self.at(5), 'occurrence_id': second},
                       ctx=self.owner_ctx)['schedule']
        self.assertFalse(done['reminder']['due'])
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT close_reason FROM reminder_occurrences WHERE id=?", (second,)).fetchone()[0], 'snoozed')

    def test_editing_only_the_text_of_a_due_reminder_keeps_its_open_occurrence(self):
        for when in ({'kind': 'once', 'at': self.at()}, {'kind': 'cron', 'cron': '0 * * * *', 'timezone': 'UTC'}):
            row = self.set(when=when)
            occurrence = self.fire(row['id'])
            with self.runtime.database.read() as uow:
                before = self.service.load(uow, row['id'])
            body = {key: value for key, value in self.reminder(text='Call the bank, new text').items() if key != 'when'}
            edited = self.ok('schedules_message_set', {**body, 'schedule_id': row['id'], 'expected_revision': before['revision']},
                             ctx=self.owner_ctx)['schedule']
            self.assertEqual((edited['reminder']['text'], edited['reminder']['due']), ('Call the bank, new text', True))
            with self.runtime.database.read() as uow:
                after = self.service.load(uow, row['id'])
                closed = uow.connection.execute("SELECT close_reason FROM reminder_occurrences WHERE id=?", (occurrence,)).fetchone()[0]
            self.assertEqual((after['current_occurrence_id'], after['state'], closed), (occurrence, 'due', None))
            self.assertEqual(after['generation'], before['generation'])
            # The same time sent back (a form that always sends it) is no retime either, even a past one-off.
            again = self.ok('schedules_message_set', {**body, 'text': 'Third text', 'when': dict(edited['when']),
                                                      'schedule_id': row['id'], 'expected_revision': edited['revision']},
                            ctx=self.owner_ctx)['schedule']
            self.assertEqual((again['reminder']['text'], again['reminder']['due']), ('Third text', True))
            with self.runtime.database.read() as uow:
                self.assertEqual(self.service.load(uow, row['id'])['current_occurrence_id'], occurrence)
        # A new reminder still needs its time.
        body = {key: value for key, value in self.reminder().items() if key != 'when'}
        self.refused('schedules_message_set', body, ctx=self.owner_ctx, says='when')

    def test_dismiss_names_the_occurrence_it_saw_and_a_stale_one_is_refused(self):
        row = self.set(when={'kind': 'cron', 'cron': '0 * * * *', 'timezone': 'UTC'})
        first = self.fire(row['id'])
        # The reminder is due with one open occurrence; a stale id is refused and nothing is closed.
        self.refused('schedules_message_dismiss', {'reminder_id': row['id'], 'occurrence_id': new_id()}, ctx=self.owner_ctx,
                     code='invalid_transition')
        with self.runtime.database.read() as uow:
            self.assertIsNone(uow.connection.execute("SELECT close_reason FROM reminder_occurrences WHERE id=?", (first,)).fetchone()[0])
        # The right one dismisses it; the repeating reminder stays active and no longer due.
        done = self.ok('schedules_message_dismiss', {'reminder_id': row['id'], 'occurrence_id': first}, ctx=self.owner_ctx)['schedule']
        self.assertEqual((done['status'], done['reminder']['due']), ('active', False))
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT close_reason FROM reminder_occurrences WHERE id=?", (first,)).fetchone()[0], 'dismissed')
        # A second Done on the occurrence it already closed does not dismiss the next one.
        second = self.fire(row['id'])
        self.assertNotEqual(first, second)
        self.refused('schedules_message_dismiss', {'reminder_id': row['id'], 'occurrence_id': first}, ctx=self.owner_ctx,
                     code='invalid_transition')
        with self.runtime.database.read() as uow:
            self.assertIsNone(uow.connection.execute("SELECT close_reason FROM reminder_occurrences WHERE id=?", (second,)).fetchone()[0])

    def test_the_reminder_block_carries_the_service_state_and_the_viewers_link_availability(self):
        gone = self.set(when={'kind': 'once', 'at': self.at(20)})
        done = self.set()
        later = self.set(when={'kind': 'once', 'at': self.at(30)})
        state = lambda ident, ctx=self.owner_ctx: self.ok('schedules_get', {'schedule_id': ident}, ctx=ctx)['schedule']['reminder']['state']
        self.assertEqual(state(gone['id']), 'scheduled')
        occurrence = self.fire(done['id'])
        self.assertEqual(state(done['id']), 'due')
        self.ok('schedules_message_dismiss', {'reminder_id': done['id'], 'occurrence_id': occurrence}, ctx=self.owner_ctx)
        self.ok('schedules_remove', {'schedule_id': gone['id']}, ctx=self.owner_ctx)
        self.assertEqual((state(done['id']), state(gone['id'])), ('dismissed', 'cancelled'))
        self.ok('schedules_pause', {'schedule_id': later['id'], 'paused': True}, ctx=self.owner_ctx)
        self.assertEqual(state(later['id']), 'paused')
        listed = {r['id']: r['reminder']['state'] for r in self.ok('schedules_list', {'shape': 'reminder'}, ctx=self.owner_ctx)['schedules']}
        self.assertEqual(listed[done['id']], 'dismissed')
        # A linked item the viewer cannot read now: no reference, link_available false (the reminder service's own check).
        link = {'type': 'task', 'id': new_id(), 'project_id': None}

        def resolve(ctx, item, uow):
            raise DomainError('not_found', 'Focus item is unavailable')
        self.runtime.focus.resolve = resolve
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE reminders SET linked_item_json=? WHERE id=?", (json.dumps(link), later['id']))
        for read in (lambda: self.ok('schedules_get', {'schedule_id': later['id']}, ctx=self.owner_ctx)['schedule'],
                     lambda: next(r for r in self.ok('schedules_list', {'shape': 'reminder'}, ctx=self.owner_ctx)['schedules']
                                  if r['id'] == later['id'])):
            block = read()['reminder']
            self.assertEqual((block['linked_item'], block['link_available']), (None, False))
        self.assertTrue(self.ok('schedules_get', {'schedule_id': done['id']}, ctx=self.owner_ctx)['schedule']['reminder']['link_available'])

    def test_list_due_returns_only_reminders_with_an_open_occurrence(self):
        waiting = self.set(when={'kind': 'once', 'at': self.at(20)})
        fired = self.set(text='Fired one')
        self.assertEqual(self.ok('schedules_list', {'shape': 'reminder', 'due': True}, ctx=self.owner_ctx)['schedules'], [])
        occurrence = self.fire(fired['id'])
        rows = self.ok('schedules_list', {'shape': 'reminder', 'due': True}, ctx=self.owner_ctx)['schedules']
        self.assertEqual([r['id'] for r in rows], [fired['id']])
        self.assertTrue(rows[0]['reminder']['due'] and rows[0]['reminder']['occurrence_id'])
        self.assertIn(waiting['id'], {r['id'] for r in self.ok('schedules_list', {'shape': 'reminder'}, ctx=self.owner_ctx)['schedules']})
        self.ok('schedules_message_dismiss', {'reminder_id': fired['id'], 'occurrence_id': occurrence}, ctx=self.owner_ctx)
        self.assertEqual(self.ok('schedules_list', {'shape': 'reminder', 'due': True}, ctx=self.owner_ctx)['schedules'], [])

    def test_not_the_recipient_a_session_or_the_applier_cannot_snooze_or_dismiss(self):
        row = self.set()
        for ctx in (self.other, self.applier):
            self.refused('schedules_message_snooze', {'reminder_id': row['id'], 'until': self.at(5)}, ctx=ctx, code='policy_denied')
            self.refused('schedules_message_dismiss', {'reminder_id': row['id']}, ctx=ctx, code='policy_denied')
        # (An agent that is not the recipient and sees no such reminder cannot be shown any more: Ordubashy is the only agent
        # that receives reminders and it manages every one of them.)
        self.refused('schedules_message_dismiss', {'reminder_id': 'no-such'}, ctx=self.lead_ctx, code='not_found')

    def test_remove_cancels_and_pause_keeps_the_cursor(self):
        row = self.set()
        paused = self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx=self.lead_ctx)['schedule']
        self.assertEqual(paused['status'], 'paused')
        self.ok('schedules_pause', {'schedule_id': row['id'], 'paused': False}, ctx=self.lead_ctx)
        removed = self.ok('schedules_remove', {'schedule_id': row['id']}, ctx=self.owner_ctx)['schedule']
        self.assertEqual(removed['status'], 'ended')
        with self.runtime.database.read() as uow:
            self.assertIsNone(uow.connection.execute("SELECT current_occurrence_id FROM reminders WHERE id=?", (row['id'],)).fetchone()[0])
        self.refused('schedules_remove', {'schedule_id': row['id']}, ctx=self.lead_ctx, code='invalid_transition')

    def test_list_filters_by_shape_and_recipient_and_shows_the_payload(self):
        reminder = self.set()
        self.create()
        rows = self.ok('schedules_list', {'shape': 'reminder'}, ctx=self.lead_ctx)['schedules']
        self.assertEqual([r['id'] for r in rows], [reminder['id']])
        self.assertEqual(rows[0]['reminder']['recipient_id'], self.lead)
        self.assertEqual(len(self.ok('schedules_list', {'shape': 'broadcast'}, ctx=self.lead_ctx)['schedules']), 1)
        self.assertEqual(len(self.ok('schedules_list', {'recipient_id': self.lead}, ctx=self.lead_ctx)['schedules']), 1)

    def test_run_now_is_for_broadcasts_only(self):
        row = self.set()
        self.refused('schedules_run_now', {'schedule_id': row['id']}, ctx=self.lead_ctx, says='reminder')


class ProjectScopeTests(ReminderFixture):
    """The shared tools also work in a project, for message schedules only. Session schedules stay Global."""

    def setUp(self):
        super().setUp()
        self.project = new_id()
        self.other_project = new_id()
        with self.runtime.database.transaction() as uow:
            for identity, slug in ((self.project, 'alpha'), (self.other_project, 'beta')):
                uow.connection.execute(
                    "INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                    (identity, slug, f'/{slug}', slug, '2026-11-22T00:00:00Z', '2026-11-22T00:00:00Z'))
        reach = frozenset({self.project})
        contexts = self.policy.contexts
        for identity, ctx in list(contexts.items()):
            contexts[identity] = replace(ctx, allowed_project_ids=reach)

        def context_for(principal_id, *, project_id=None, review_project_id=None, uow=None, **_):
            return replace(contexts[principal_id], project_id=project_id, review_project_id=review_project_id)
        self.policy.context_for = context_for
        self.owner_ctx, self.lead_ctx = contexts[self.owner], contexts[self.lead]
        self.permanent, self.other, self.applier = (contexts.get(c.principal_id, c) for c in (self.permanent, self.other, self.applier))

    def in_project(self, operation, args, ctx=None, project=None, **extra):
        result = self.runtime.application.invoke(ctx or self.lead_ctx, operation, args, InvocationOptions(
            project_id=project or self.project, idempotency_key=new_id()))
        return result

    def ok_in(self, operation, args, ctx=None, **extra):
        result = self.in_project(operation, args, ctx, **extra)
        self.assertEqual(result.status, 'ok', result.error and dict(result.error))
        return dict(result.data)

    def make_session_schedule(self):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO schedules(id,revision,scope,project_id,name,created_by,created_at,updated_by,updated_at,when_json,"
                "occurrence_count,action_kind,action_ref_json,status) VALUES(?,1,'global',NULL,'Flow',?,?,?,?,?,0,'session',?,'active')",
                (identity, self.lead, '2026-11-22T00:00:00Z', self.lead, '2026-11-22T00:00:00Z',
                 json.dumps({'kind': 'cron', 'cron': '0 9 * * 1', 'timezone': 'UTC'}),
                 json.dumps({'title': 'flow', 'brief': 'x', 'type': 'general'})))
        return identity

    def test_a_project_reminder_and_broadcast_are_created_listed_read_paused_and_removed(self):
        for ctx in (self.lead_ctx, self.owner_ctx):
            reminder = self.ok_in('schedules_message_set', self.reminder(), ctx)['schedule']
            broadcast = self.ok_in('schedules_message_set', self.definition(), ctx)['schedule']
            self.assertEqual((reminder['scope'], reminder['project_id']), ('project', self.project))
            self.assertEqual((broadcast['scope'], broadcast['project_id']), ('project', self.project))
            listed = {row['id'] for row in self.ok_in('schedules_list', {}, ctx)['schedules']}
            self.assertTrue({reminder['id'], broadcast['id']} <= listed)
            # Listed at Global the same rows are seen, with everything else; another project sees none of them.
            self.assertTrue({reminder['id'], broadcast['id']} <= {
                row['id'] for row in self.ok('schedules_list', {}, ctx=ctx)['schedules']})
            self.assertFalse({reminder['id'], broadcast['id']} & {
                row['id'] for row in self.ok_in('schedules_list', {}, ctx, project=self.other_project)['schedules']}
                if self.in_project('schedules_list', {}, ctx, project=self.other_project).status == 'ok' else set())
            for row in (reminder, broadcast):
                got = self.ok('schedules_get', {'schedule_id': row['id']}, ctx=ctx)['schedule']      # by id alone, whatever its scope
                self.assertEqual(got['project_id'], self.project)
                self.assertEqual(self.ok_in('schedules_get', {'schedule_id': row['id']}, ctx)['schedule']['id'], row['id'])
                self.ok_in('schedules_history', {'schedule_id': row['id']}, ctx)
                self.assertEqual(self.ok_in('schedules_pause', {'schedule_id': row['id'], 'paused': True}, ctx)['schedule']['status'], 'paused')
                self.ok_in('schedules_pause', {'schedule_id': row['id'], 'paused': False}, ctx)
                self.assertEqual(self.ok_in('schedules_remove', {'schedule_id': row['id']}, ctx)['schedule']['status'], 'ended')

    def test_a_project_reminder_is_snoozed_and_dismissed_in_its_project(self):
        row = self.ok_in('schedules_message_set', self.reminder())['schedule']
        r = self.in_project('schedules_message_snooze', {'reminder_id': row['id'], 'until': self.at(6)}, self.lead_ctx)
        self.assertEqual(r.status, 'ok', repr(r)[:600]) if r.status == 'ok' else self.fail(repr(r).replace(chr(10), ' ')[:700])
        self.fire(row['id'])
        r = self.in_project('schedules_message_dismiss', {'reminder_id': row['id']}, self.lead_ctx)
        self.assertEqual(r.status, 'ok', repr(r)[:600]) if r.status == 'ok' else self.fail(repr(r).replace(chr(10), ' ')[:700])

    def test_a_migrated_project_scoped_message_row_is_paused_and_removed_through_scope_project(self):
        # A row the migration put in a project (scope project, its payload in the same project) is managed from that project.
        for make in (lambda: self.create(), lambda: self.set()):
            row = make()
            with self.runtime.database.transaction() as uow:
                uow.connection.execute("UPDATE schedules SET scope='project', project_id=? WHERE id=?", (self.project, row['id']))
                uow.connection.execute("UPDATE broadcasts SET project_id=? WHERE id=?", (self.project, row['id']))
                uow.connection.execute("UPDATE reminders SET project_id=? WHERE id=?", (self.project, row['id']))
            for ctx in (self.lead_ctx, self.owner_ctx):
                paused = self.ok_in('schedules_pause', {'schedule_id': row['id'], 'paused': True, 'scope': 'project'}, ctx)['schedule']
                self.assertEqual((paused['status'], paused['project_id']), ('paused', self.project))
                self.ok_in('schedules_pause', {'schedule_id': row['id'], 'paused': False, 'scope': 'project'}, ctx)
            removed = self.ok_in('schedules_remove', {'schedule_id': row['id'], 'scope': 'project'}, self.owner_ctx)['schedule']
            self.assertEqual(removed['status'], 'ended')
            # From another project the row is not found, whatever the scope argument says.
            self.assertEqual(self.in_project('schedules_remove', {'schedule_id': row['id'], 'scope': 'project'},
                                             project=self.other_project).status, 'error')

    def test_a_write_from_another_project_does_not_find_the_row(self):
        row = self.ok_in('schedules_message_set', self.reminder())['schedule']
        result = self.in_project('schedules_pause', {'schedule_id': row['id'], 'paused': True}, project=self.other_project)
        self.assertEqual(result.status, 'error')

    def test_a_project_scoped_create_by_a_role_that_does_not_reach_the_project_is_refused(self):
        # Reaches only the first project: the second is refused whoever asks, and so is a role that is not a manager.
        for ctx in (self.lead_ctx, self.owner_ctx):
            self.assertEqual(self.in_project('schedules_message_set', self.reminder(), ctx, project=self.other_project).status, 'error')
        for ctx in (self.permanent, self.other, self.applier):
            self.assertEqual(self.in_project('schedules_message_set', self.reminder(), ctx).status, 'error')

    def test_session_schedules_are_never_reached_from_a_project(self):
        identity = self.make_session_schedule()
        for operation, args in (('schedules_get', {}), ('schedules_history', {}), ('schedules_pause', {'paused': True}),
                                ('schedules_remove', {}), ('schedules_run_now', {})):
            result = self.in_project(operation, {'schedule_id': identity, **args})
            self.assertEqual((operation, result.status, result.error and result.error['code']),
                             (operation, 'error', 'validation_error'))
        self.assertNotIn(identity, {row['id'] for row in self.ok_in('schedules_list', {})['schedules']})
        self.assertEqual(self.in_project('schedules_list', {'kind': 'session'}).status, 'error')
        # Still seen, paused and removed at Global as before; the row was never touched from the project.
        self.assertIn(identity, {row['id'] for row in self.ok('schedules_list', {}, ctx=self.lead_ctx)['schedules']})
        self.assertEqual(self.ok('schedules_get', {'schedule_id': identity}, ctx=self.lead_ctx)['schedule']['status'], 'active')

    def test_a_session_schedule_cannot_be_created_or_moved_into_a_project(self):
        result = self.in_project('schedules_session_set', {'title': 'Flow', 'brief': 'x',
                                                           'when': {'kind': 'cron', 'cron': '0 9 * * 1', 'timezone': 'UTC'}})
        # The tool is unchanged: it raises its card as before and the project plays no part in it.
        self.assertIn(result.status, ('error', 'signoff_required'))
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM schedules WHERE scope='project' AND action_kind<>'message'").fetchone()[0], 0)

    def test_the_project_inventory_shows_a_new_project_reminder(self):
        row = self.ok_in('schedules_message_set', {'shape': 'reminder', 'target': 'owner', 'text': 'Call the bank',
                                                   'when': {'kind': 'once', 'at': self.at()}}, self.owner_ctx)['schedule']
        with self.runtime.database.read() as uow:
            found = Inventory.reminder_row(uow, row['id'], self.project)
            self.assertEqual((found['text'], found['state']), ('Call the bank', 'scheduled'))
            self.assertIsNone(Inventory.reminder_row(uow, row['id'], None))
            self.assertIsNone(Inventory.reminder_row(uow, row['id'], self.other_project))
            self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM reminders WHERE project_id=?", (self.project,)).fetchone()[0], 1)

    def test_the_shared_tools_still_take_the_old_calls_unchanged(self):
        # No scope argument and no project: the same call as before the change.
        row = self.set()
        self.assertEqual(row['scope'], 'global')
        for operation, args in (('schedules_get', {'schedule_id': row['id']}), ('schedules_history', {'schedule_id': row['id']}),
                                ('schedules_list', {}), ('schedules_pause', {'schedule_id': row['id'], 'paused': True}),
                                ('schedules_remove', {'schedule_id': row['id']})):
            self.ok(operation, args, ctx=self.lead_ctx)


class RemovedReminderToolTests(unittest.TestCase):
    NAMES = ('reminders_create', 'reminders_get', 'reminders_list', 'reminders_update', 'reminders_snooze', 'reminders_dismiss',
             'reminders_cancel', 'owner_reminder', 'owner_reminders_list')

    def test_removed_names_are_closed_and_overrides_are_read_without_them(self):
        self.assertTrue(set(self.NAMES) <= REMOVED)
        saved = {name: 'allow' for name in self.NAMES} | {'tasks_get': 'allow'}
        self.assertEqual(without_removed(saved, None), {'tasks_get': 'allow'})

    def test_no_registered_tool_keeps_a_removed_name_and_none_is_a_card(self):
        from qorqut.composition import policy
        from qorqut.composition.catalog import builtin_registry
        registry = builtin_registry()
        for name in self.NAMES:
            self.assertFalse(registry.known(name), name)
        for name in ('schedules_message_set', 'schedules_message_snooze', 'schedules_message_dismiss'):
            self.assertNotIn(name, policy.SCHEDULES_SIGNOFF)

    def test_pending_card_on_a_removed_reminder_tool_closes(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript('''CREATE TABLE change_sequences(name TEXT, value INTEGER);
            INSERT INTO change_sequences VALUES('signoffs', 0);
            CREATE TABLE signoffs(id TEXT, state TEXT, operation_name TEXT, status_revision INTEGER,
                updated_sequence INTEGER, updated_at TEXT, error_json TEXT, execution_json TEXT);
            INSERT INTO signoffs VALUES('one','pending','reminders_create',1,0,'','{}','{}');''')
        _close_removed_cards(db)
        self.assertEqual(db.execute('SELECT state FROM signoffs').fetchone()[0], 'conflicted')


class RemovedBroadcastTests(unittest.TestCase):
    def test_removed_names_and_overrides(self):
        names = {'broadcast_recipients', *(f'broadcasts_{x}' for x in ('create', 'update', 'pause', 'resume', 'cancel', 'send_now', 'list', 'get'))}
        self.assertTrue(names <= REMOVED)
        self.assertEqual(without_removed({'broadcasts_create': 'deny', 'other': 'allow'}, None), {'other': 'allow'})

    def test_pending_card_closes(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript('''CREATE TABLE change_sequences(name TEXT, value INTEGER);
            INSERT INTO change_sequences VALUES('signoffs', 0);
            CREATE TABLE signoffs(id TEXT, state TEXT, operation_name TEXT, status_revision INTEGER,
                updated_sequence INTEGER, updated_at TEXT, error_json TEXT, execution_json TEXT);
            INSERT INTO signoffs VALUES('one','pending','broadcasts_create',1,0,'','{}','{}');''')
        _close_removed_cards(db)
        state, error = db.execute('SELECT state,error_json FROM signoffs').fetchone()
        self.assertEqual(state, 'conflicted')
        self.assertEqual(json.loads(error)['message'], 'the tool was replaced; ask again')
