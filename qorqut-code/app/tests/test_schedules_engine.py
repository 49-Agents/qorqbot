"""Tests for the unified scheduling engine, session action handler, DST handling, and lifecycle."""
from datetime import datetime, timedelta, timezone
import json
import time
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.storage.repositories import decode_row

from qorqut.inbox.broadcasts import BroadcastDispatcher, Broadcasts
from qorqut.migration import upgrade
from qorqut.schedules.engine import ScheduleEngine
from qorqut.schedules.handlers import HandlerRegistry, default_handlers
from qorqut.schedules.timing import stamp
from qorqut.service.changes import ChangeFeed
from qorqut_operations.inbox.dispatch import insert_pending_deliveries

from test_workflow_runs import PLAIN_REF, RunCase


class ScheduleEngineTests(RunCase):
    def setUp(self):
        super().setUp()
        self.engine = ScheduleEngine(self.runtime, clock=lambda: self.now, interval=5.0)

    def insert_schedule(self, *, schedule_id=None, when_json, workflow_ref=PLAIN_REF, start=None,
                        status='active', next_at=None, last_slot=None, occurrence_count=0,
                        created_at=None, legacy_ref=None):
        identity = schedule_id or new_id()
        start = start or {'title': workflow_ref.split('/')[-1], 'type': 'general', 'workflow': workflow_ref, 'toolkits': []}
        created = created_at or stamp(self.now)
        with self.runtime.database.transaction() as uow:
            uow.repository('schedules', project_id=None).insert({
                'id': identity,
                'scope': 'global',
                'project_id': None,
                'name': workflow_ref,
                'created_by': self.owner,
                'created_at': created,
                'updated_by': self.owner,
                'updated_at': created,
                'when_json': when_json,
                'occurrence_count': occurrence_count,
                'next_at': next_at,
                'last_slot': last_slot,
                'action_kind': 'session',
                'action_ref_json': start,
                'status': status,
                'paused_reason': None,
                'paused_by': None,
                'approval_json': None,
                'legacy_ref': legacy_ref,
            })
        return identity

    def firings(self, schedule_id):
        with self.runtime.database.read() as uow:
            rows = uow.connection.execute(
                'SELECT * FROM schedule_firings WHERE schedule_id=? ORDER BY fired_at, rowid',
                (schedule_id,),
            ).fetchall()
            return [decode_row(row) for row in rows]

    def end(self, session_id):
        """The session of a run ends, so the schedule is no longer busy."""
        self.ok('sessions_stop', {'session_id': session_id}, ctx=self.manager)

    def run_pass(self):
        return self.engine.tick()

    def test_cron_fire_and_revision_stays_unchanged(self):
        # Scheduled 1 hour ahead: first pass sets next_at without firing, then fires at 04:00Z.
        sid = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 4 * * *', 'timezone': 'UTC'})
        self.assertEqual(self.run_pass(), [])
        row = self.schedule(sid)
        self.assertEqual((row['last_slot'], row['next_at'], row['revision'], row['occurrence_count']),
                         ('2026-11-21T04:00:00.000000Z', '2026-11-22T04:00:00.000000Z', 1, 0))
        self.assertEqual(self.firings(sid), [])

        self.now = self.now.replace(hour=4, minute=0, second=5)
        produced = self.run_pass()
        self.assertEqual(len(produced), 1)
        run_id = produced[0]['session_id']
        run = self.record(run_id)
        self.assertEqual((run['state'], run['requested_kind'], run['schedule_id'], run['workflow_ref']),
                         ('queued', 'schedule', sid, PLAIN_REF))

        row = self.schedule(sid)
        self.assertEqual((row['last_slot'], row['next_at'], row['revision'], row['occurrence_count'], row['status']),
                         ('2026-11-22T04:00:00.000000Z', '2026-11-23T04:00:00.000000Z', 1, 1, 'active'))
        firing, = self.firings(sid)
        self.assertEqual((firing['schedule_revision'], firing['slot'], firing['wall_slot'], firing['claim_outcome'],
                          firing['skipped_count'], firing['produced_ref_json']),
                         (1, '2026-11-22T04:00:00.000000Z', '2026-11-22T04:00', 'claimed', 0, {'session_id': run_id}))

    def test_first_slot_with_null_next_at_fires_under_one_hour_else_waits(self):
        recent = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'})
        # self.now is 03:00:30Z -> 30s old -> fires immediately
        produced = self.run_pass()
        self.assertEqual(len(produced), 1)
        self.assertEqual(self.schedule(recent)['last_slot'], '2026-11-22T03:00:00.000000Z')

        self.now = self.now.replace(hour=8, minute=0, second=0)
        stale = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'})
        self.assertEqual(self.run_pass(), [])
        row = self.schedule(stale)
        self.assertEqual((row['last_slot'], row['next_at']),
                         ('2026-11-22T03:00:00.000000Z', '2026-11-23T03:00:00.000000Z'))
        self.assertEqual(self.firings(stale), [])

    def test_downtime_catch_up_fires_once_with_skipped_count(self):
        sid = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'})
        first, = self.run_pass()
        self.end(first['session_id'])

        self.now += timedelta(days=3, hours=1)  # missed Nov 23 and Nov 24; Nov 25 03:00 is due
        later, = self.run_pass()
        self.assertNotEqual(later['session_id'], first['session_id'])
        row = self.schedule(sid)
        self.assertEqual((row['occurrence_count'], row['revision'], row['last_slot']),
                         (2, 1, '2026-11-25T03:00:00.000000Z'))
        firings = self.firings(sid)
        self.assertEqual([(f['claim_outcome'], f['skipped_count']) for f in firings],
                         [('claimed', 0), ('claimed', 2)])

    def test_overlap_records_skipped_overlap_and_advances_cursor(self):
        sid = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'})
        self.assertEqual(len(self.run_pass()), 1)
        self.now += timedelta(days=3)
        self.assertEqual(self.run_pass(), [])
        row = self.schedule(sid)
        self.assertEqual((row['last_slot'], row['next_at'], row['occurrence_count'], row['revision']),
                         ('2026-11-25T03:00:00.000000Z', '2026-11-26T03:00:00.000000Z', 1, 1))
        firings = self.firings(sid)
        self.assertEqual([(f['claim_outcome'], f['skipped_count'], f['produced_ref_json']) for f in firings],
                         [('claimed', 0, {'session_id': firings[0]['produced_ref_json']['session_id']}),
                          ('skipped_overlap', 2, None)])

    def test_claim_error_records_claim_failed_and_advances_cursor_with_rollback(self):
        class FailingHandler:
            def validate(self, ref, ctx, uow):
                pass

            def first_slot(self, schedule, now):
                return self.real.first_slot(schedule, now)

            def busy(self, schedule, uow):
                return False

            def claim(self, schedule, slot, uow):
                uow.connection.execute(
                    "INSERT INTO principals(id,kind,display_name,created_at,updated_at) "
                    "VALUES('partial-write','agent','Partial','now','now')"
                )
                raise RuntimeError('simulated claim failure')

            def describe(self, ref):
                return 'failing'

            def result(self, produced_ref, uow):
                return None

        failing = FailingHandler()
        failing.real = self.engine.handlers.get('session')
        engine = ScheduleEngine(self.runtime, clock=lambda: self.now,
                                handlers=HandlerRegistry().register('session', failing))
        sid = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'})
        self.assertEqual(engine.tick(), [])
        row = self.schedule(sid)
        self.assertEqual((row['last_slot'], row['next_at'], row['occurrence_count'], row['revision']),
                         ('2026-11-22T03:00:00.000000Z', '2026-11-23T03:00:00.000000Z', 0, 1))
        firing, = self.firings(sid)
        self.assertEqual((firing['claim_outcome'], firing['detail'], firing['produced_ref_json']),
                         ('claim_failed', 'simulated claim failure', None))
        with self.runtime.database.read() as uow:
            self.assertIsNone(uow.connection.execute("SELECT id FROM principals WHERE id='partial-write'").fetchone())

    def test_once_interval_and_max_occurrences_end_cleanly(self):
        # 1. once in the future -> waits, then fires once and ends.
        target = self.now + timedelta(minutes=15)
        once_id = self.insert_schedule(when_json={'kind': 'once', 'at': stamp(target), 'timezone': 'UTC'})
        self.assertEqual(self.run_pass(), [])
        self.assertEqual((self.schedule(once_id)['status'], self.schedule(once_id)['next_at']), ('active', stamp(target)))
        self.now = target
        self.assertEqual(len(self.run_pass()), 1)
        self.assertEqual((self.schedule(once_id)['status'], self.schedule(once_id)['next_at'],
                          self.schedule(once_id)['occurrence_count'], self.schedule(once_id)['revision']),
                         ('ended', None, 1, 1))

        # 2. once older than 1h at first_slot -> skipped_invalid "time has passed" and ended.
        expired_id = self.insert_schedule(when_json={'kind': 'once', 'at': stamp(self.now - timedelta(hours=2)), 'timezone': 'UTC'})
        self.assertEqual(self.run_pass(), [])
        self.assertEqual((self.schedule(expired_id)['status'], self.schedule(expired_id)['next_at']), ('ended', None))
        exp_firing, = self.firings(expired_id)
        self.assertEqual((exp_firing['claim_outcome'], exp_firing['detail']), ('skipped_invalid', 'time has passed'))

        # 3. interval without anchor fires immediately, catches up with skipped_count, and ends on max_occurrences.
        start = self.now
        int_id = self.insert_schedule(when_json={'kind': 'interval', 'every': 10, 'unit': 'minutes',
                                                 'timezone': 'UTC', 'max_occurrences': 2},
                                      )
        r1, = self.run_pass()
        self.assertEqual((self.schedule(int_id)['last_slot'], self.schedule(int_id)['next_at'],
                          self.schedule(int_id)['occurrence_count']),
                         (stamp(start), stamp(start + timedelta(minutes=10)), 1))
        self.end(r1['session_id'])

        self.now = start + timedelta(minutes=35)
        self.assertEqual(len(self.run_pass()), 1)
        row = self.schedule(int_id)
        self.assertEqual((row['status'], row['next_at'], row['occurrence_count'], row['last_slot'], row['revision']),
                         ('ended', None, 2, stamp(start + timedelta(minutes=30)), 1))
        firings = self.firings(int_id)
        self.assertEqual([(f['claim_outcome'], f['skipped_count']) for f in firings],
                         [('claimed', 0), ('claimed', 2)])

    def test_bad_schedule_pauses_and_does_not_stop_others(self):
        bad_cron = self.insert_schedule(when_json={'kind': 'cron', 'cron': '* * * * 9', 'timezone': 'UTC'})
        bad_start = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'},
                                         start={'title': 'x', 'type': 'general'})   # no brief and no workflow: the database says so
        good = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'})

        produced = self.run_pass()
        self.assertEqual(len(produced), 1)
        self.assertEqual(self.record(produced[0]['session_id'])['schedule_id'], good)
        self.assertEqual((self.schedule(bad_cron)['status'], self.schedule(bad_start)['status'], self.schedule(good)['status']),
                         ('paused', 'paused', 'active'))
        self.assertEqual(self.firings(bad_cron)[0]['claim_outcome'], 'skipped_invalid')
        self.assertEqual(self.firings(bad_start)[0]['claim_outcome'], 'skipped_invalid')
        self.assertEqual(len(self.events('schedule_paused')), 2)

    def test_a_missing_type_is_found_when_the_session_opens_not_inside_the_engine(self):
        # The type file is read when the sessions pass opens the session, never inside the engine's write unit: the firing is
        # claimed, the session is refused at open, and the schedule is paused with the reason Ordubashy is told.
        from unittest import mock
        from qorqut.sessions import types as session_types
        sid = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'},
                                   start={'title': 'x', 'type': 'no-such-type', 'brief': 'B'})
        inside = []
        original_pass, original_get = self.engine.pass_in_uow, session_types.get

        def watched_pass(uow, **kwargs):
            inside.append(True)
            try:
                return original_pass(uow, **kwargs)
            finally:
                inside.pop()

        def watched_get(*args, **kwargs):
            self.assertEqual(inside, [], 'a type file was read inside the engine pass')
            return original_get(*args, **kwargs)

        with mock.patch.object(self.engine, 'pass_in_uow', watched_pass), mock.patch.object(session_types, 'get', watched_get):
            produced = self.run_pass()
        session_id = produced[0]['session_id']
        self.assertEqual(self.firings(sid)[0]['claim_outcome'], 'claimed')
        self.assertEqual(self.schedule(sid)['status'], 'active')
        self.assertEqual(self.session_row(session_id)['state'], 'queued')
        self.tickle(3)
        row = self.session_row(session_id)
        self.assertEqual((row['state'], row['end_reason']), ('crashed', 'refused'))
        paused = self.schedule(sid)
        self.assertEqual(paused['status'], 'paused')
        self.assertIn('no-such-type', paused['paused_reason'])
        self.assertEqual(self.chat.opened, [])

    def test_a_scheduled_session_has_its_extensions_switched_on_before_its_run_starts(self):
        # The engine run reads the workflow through the agent's selection, which hides the package of an extension that is not
        # switched on for it: the switch is written in the same unit that makes the session (database only), not at open time.
        from types import SimpleNamespace as NS
        switched = []
        registry = NS(on_for=lambda agent, connection=None: ('run-flows',), check_switch=lambda *args, **kwargs: 'session',
                      switch=lambda ext, agent, on, uow: switched.append((ext, agent, on)) or True)
        self.runtime.extension_registry = registry
        self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'},
                             start={'title': 'x', 'type': 'general', 'workflow': PLAIN_REF, 'toolkits': ['run-flows']})
        produced, = self.run_pass()
        session_id = produced['session_id']
        self.assertEqual(switched, [('run-flows', session_id, True)])
        self.assertEqual(self.record(session_id)['state'], 'queued')

    def test_a_schedule_blocked_by_a_waiting_session_tells_ordubashy_once(self):
        sid = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'})
        first, = self.run_pass()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE sessions SET state='waiting' WHERE id=?", (first['session_id'],))
        for _ in range(3):
            self.now += timedelta(days=1)
            self.assertEqual(self.run_pass(), [])
        self.assertEqual([f['claim_outcome'] for f in self.firings(sid)], ['claimed', 'skipped_overlap', 'skipped_overlap', 'skipped_overlap'])
        notices = [item for item in self.events('schedule_blocked')]
        self.assertEqual(len(notices), 1)
        self.assertIn(first['session_id'], notices[0][1])
        self.assertEqual(self.schedule(sid)['status'], 'active')

    def test_dst_fold_minute_is_skipped(self):
        # America/New_York falls back on 2026-11-01 at 02:00 EDT -> 01:00 EST:
        # 01:30 fold=0 is 2026-11-01T05:30:00Z; 01:30 fold=1 is 2026-11-01T06:30:00Z.
        self.now = datetime(2026, 11, 1, 5, 30, 10, tzinfo=timezone.utc)
        sid = self.insert_schedule(when_json={'kind': 'cron', 'cron': '30 1 * * *', 'timezone': 'America/New_York'})
        self.assertEqual(len(self.run_pass()), 1)
        row = self.schedule(sid)
        self.assertEqual((row['last_slot'], row['next_at']),
                         ('2026-11-01T05:30:00.000000Z', '2026-11-02T06:30:00.000000Z'))

        # At 06:30:10Z (01:30 fold=1), nothing fires again.
        self.now = datetime(2026, 11, 1, 6, 30, 10, tzinfo=timezone.utc)
        self.assertEqual(self.run_pass(), [])
        self.assertEqual(len(self.firings(sid)), 1)

        # Also when first_slot is evaluated right after a fold=1 minute, fold=1 is skipped and fold=0 is recorded.
        self.now = datetime(2026, 11, 1, 6, 28, 10, tzinfo=timezone.utc)  # 01:28:10 EST (fold=1)
        minute_id = self.insert_schedule(when_json={'kind': 'cron', 'cron': '28 1 * * *', 'timezone': 'America/New_York'})
        self.assertEqual(self.run_pass(), [])
        self.assertEqual((self.schedule(minute_id)['last_slot'], self.schedule(minute_id)['next_at']),
                         ('2026-11-01T05:28:00.000000Z', '2026-11-02T06:28:00.000000Z'))

    def test_migrated_hourly_schedule_fires_at_19_00_once_and_restart_does_not_refire(self):
        hourly_id = '7d1e2f3a-0000-4000-8000-000000000010'
        self.now = datetime(2026, 12, 18, 18, 59, 59, tzinfo=timezone.utc)
        self.insert_schedule(
            schedule_id=hourly_id,
            when_json={'kind': 'cron', 'cron': '0 8-18 * * *', 'timezone': 'America/Manaus'},
            workflow_ref=PLAIN_REF,
            last_slot='2026-12-18T18:00:00.000000Z',
            next_at='2026-12-18T19:00:00.000000Z',
            created_at='2026-12-18T12:30:00.000000Z',
            legacy_ref=json.dumps({'id': hourly_id, 'table': 'workflow_schedules', 'agent_id': self.worker, 'timezone_was_null': False}),
        )
        self.assertEqual(self.run_pass(), [])

        self.now = datetime(2026, 12, 18, 19, 0, 0, tzinfo=timezone.utc)
        produced = self.run_pass()
        self.assertEqual(len(produced), 1)
        row = self.schedule(hourly_id)
        self.assertEqual((row['last_slot'], row['next_at'], row['occurrence_count']),
                         ('2026-12-18T19:00:00.000000Z', '2026-12-18T20:00:00.000000Z', 1))
        self.assertEqual(len(self.runs_of(schedule_id=hourly_id)), 1)
        self.assertEqual(len(self.firings(hourly_id)), 1)

        # Simulate restart with a fresh ScheduleEngine at 19:00:30Z: does not fire again.
        self.now = datetime(2026, 12, 18, 19, 0, 30, tzinfo=timezone.utc)
        restarted = ScheduleEngine(self.runtime, clock=lambda: self.now)
        self.assertEqual(restarted.tick(), [])
        self.assertEqual(len(self.runs_of(schedule_id=hourly_id)), 1)
        self.assertEqual(len(self.firings(hourly_id)), 1)

    def test_handler_describe_result_and_thread_wake_on_schedule_write(self):
        handlers = default_handlers(self.runtime, clock=lambda: self.now)
        handler = handlers.get('session')
        self.assertIn(PLAIN_REF, handler.describe({'workflow': PLAIN_REF, 'type': 'general'}))

        feed = ChangeFeed()
        engine = ScheduleEngine(self.runtime, clock=lambda: self.now, interval=60.0, changes=feed)
        self.assertIn('schedules', feed.watched_tables())
        engine.start()
        self.addCleanup(engine.stop)
        self.assertTrue(engine.thread.is_alive())
        self.assertEqual(engine.thread.name, 'schedule-engine')

        sid = self.insert_schedule(when_json={'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'})
        # Simulate ChangeFeed commit publication for a schedules write
        feed.publish_commit(captured=[], operation='schedules_session_set', project_id=None, wrote=True,
                            touched_tables=('schedules',))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not self.runs_of(schedule_id=sid):
            time.sleep(0.02)
        runs = self.runs_of(schedule_id=sid)
        self.assertEqual(len(runs), 1)
        with self.runtime.database.read() as uow:
            self.assertEqual(handler.result({'session_id': runs[0]['id']}, uow)['status'], 'pending')
        engine.stop()
        self.assertIsNone(engine.thread)


class MessageScheduleEngineTests(RunCase):
    def setUp(self):
        super().setUp()
        self.runtime.require_authority = lambda: None
        self.runtime.inbox.messages = NS(peer=lambda *args, **kwargs: None)
        self.runtime.broadcasts = Broadcasts(self.runtime.inbox).register()
        self.engine = ScheduleEngine(self.runtime, clock=lambda: self.now, interval=5.0)
        self.handler = self.engine.handlers.get('message')

    def insert_message_schedule(self, *, schedule_id=None, when_json, status='active', next_at=None,
                                last_slot=None, occurrence_count=0, delivery='inbox',
                                message='Ping workers', recipients=None, created_at=None, legacy_ref=None):
        identity = schedule_id or new_id()
        created = created_at or stamp(self.now)
        recips = recipients if recipients is not None else [{'agent_id': self.worker, 'project_id': None}]
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                'INSERT INTO broadcasts(id,project_id,sender_id,created_by,delivery,message,recipients_json,created_at) '
                'VALUES(?,NULL,?,?,?,?,?,?)',
                (identity, self.owner, self.owner, delivery, message, json.dumps(recips), created),
            )
            uow.repository('schedules', project_id=None).insert({
                'id': identity,
                'scope': 'global',
                'project_id': None,
                'name': 'Broadcast',
                'created_by': self.owner,
                'created_at': created,
                'updated_by': self.owner,
                'updated_at': created,
                'when_json': when_json,
                'occurrence_count': occurrence_count,
                'next_at': next_at,
                'last_slot': last_slot,
                'action_kind': 'message',
                'action_ref_json': {'broadcast_id': identity},
                'status': status,
                'paused_reason': None,
                'paused_by': None,
                'approval_json': None,
                'legacy_ref': legacy_ref,
            })
        return identity

    def deliveries(self, broadcast_id):
        with self.runtime.database.read() as uow:
            rows = uow.connection.execute(
                'SELECT * FROM broadcast_deliveries WHERE broadcast_id=? ORDER BY occurrence, recipient_id',
                (broadcast_id,),
            ).fetchall()
            return [decode_row(row) for row in rows]

    def firings(self, schedule_id):
        with self.runtime.database.read() as uow:
            rows = uow.connection.execute(
                'SELECT * FROM schedule_firings WHERE schedule_id=? ORDER BY fired_at, rowid',
                (schedule_id,),
            ).fetchall()
            return [decode_row(row) for row in rows]

    def test_message_cron_firing_creates_pending_deliveries_and_aggregates_result(self):
        # SetUp self.now is 2026-11-22T03:00:30Z -> next 04:00Z is strictly in future.
        sid = self.insert_message_schedule(
            when_json={'kind': 'cron', 'cron': '0 4 * * *', 'timezone': 'UTC'},
            recipients=[
                {'agent_id': self.worker, 'project_id': None},
                {'agent_id': self.manager.principal_id, 'project_id': None},
            ],
        )
        self.assertEqual(self.engine.tick(), [])
        row = self.schedule(sid)
        self.assertEqual((row['next_at'], row['last_slot'], row['revision']),
                         ('2026-11-22T04:00:00.000000Z', None, 1))

        self.now = self.now.replace(hour=4, minute=0, second=5)
        produced = self.engine.tick()
        self.assertEqual(produced, [{'broadcast_id': sid, 'occurrence': 1}])

        pending = self.deliveries(sid)
        self.assertEqual(len(pending), 2)
        for item in pending:
            self.assertEqual(item['state'], 'pending')
            self.assertEqual(item['occurrence'], 1)
            payload = item['payload_json']
            self.assertEqual((payload['sender_id'], payload['delivery'], payload['message'], payload['trigger'],
                              payload['scheduled_at']),
                             (self.owner, 'inbox', 'Ping workers', 'schedule', '2026-11-22T04:00:00Z'))
        with self.runtime.database.read() as uow:
            res = self.handler.result({'broadcast_id': sid, 'occurrence': 1}, uow)
        self.assertEqual((res['status'], res['state']), ('pending', 'pending'))

        dispatcher = BroadcastDispatcher(self.runtime, self.runtime.broadcasts, clock=lambda: self.now)
        self.assertEqual(dispatcher.tick(), sid)
        with self.runtime.database.read() as uow:
            res = self.handler.result({'broadcast_id': sid, 'occurrence': 1}, uow)
        self.assertEqual((res['status'], res['state']), ('done', 'delivered'))

    def test_message_downtime_reports_earliest_slot_and_advances_cursor_past_now(self):
        # Missed 04:00, 05:00, 06:00 -> now is 06:30:
        # reported slot & scheduled_at = earliest outstanding 04:00; cursor last_slot = 06:00, next_at = 07:00.
        sid = self.insert_message_schedule(
            when_json={'kind': 'cron', 'cron': '0 * * * *', 'timezone': 'UTC'},
            next_at='2026-11-22T04:00:00Z',
            last_slot=None,
        )
        self.now = self.now.replace(hour=6, minute=30, second=0)
        produced = self.engine.tick()
        self.assertEqual(produced, [{'broadcast_id': sid, 'occurrence': 1}])

        row = self.schedule(sid)
        self.assertEqual((row['last_slot'], row['next_at'], row['occurrence_count'], row['revision']),
                         ('2026-11-22T06:00:00.000000Z', '2026-11-22T07:00:00.000000Z', 1, 1))
        firing, = self.firings(sid)
        self.assertEqual((firing['slot'], firing['wall_slot'], firing['skipped_count'], firing['claim_outcome']),
                         ('2026-11-22T04:00:00.000000Z', '2026-11-22T04:00', 2, 'claimed'))
        delivery, = self.deliveries(sid)
        self.assertEqual(delivery['payload_json']['scheduled_at'], '2026-11-22T04:00:00Z')
        self.assertEqual(self.engine.tick(), [])

    def test_interval_without_at_is_not_fired_at_create_and_fires_at_first_period(self):
        start = self.now
        sid = self.insert_message_schedule(
            when_json={'kind': 'interval', 'every': 15, 'unit': 'minutes', 'timezone': 'UTC'},
        )
        self.assertEqual(self.engine.tick(), [])
        row = self.schedule(sid)
        self.assertEqual((row['next_at'], row['last_slot'], row['occurrence_count']),
                         (stamp(start + timedelta(minutes=15)), None, 0))
        self.assertEqual(self.deliveries(sid), [])

        self.now = start + timedelta(minutes=15)
        self.assertEqual(self.engine.tick(), [{'broadcast_id': sid, 'occurrence': 1}])
        row = self.schedule(sid)
        self.assertEqual((row['occurrence_count'], row['next_at']), (1, stamp(start + timedelta(minutes=30))))

    def test_max_occurrences_exhaustion_pauses_with_finished_reason_and_no_revision_bump(self):
        start = self.now
        sid = self.insert_message_schedule(
            when_json={'kind': 'interval', 'every': 10, 'unit': 'minutes', 'at': stamp(start),
                       'timezone': 'UTC', 'max_occurrences': 2},
            next_at=stamp(start),
        )
        self.assertEqual(len(self.engine.tick()), 1)
        self.assertEqual(self.schedule(sid)['status'], 'active')

        self.now = start + timedelta(minutes=10)
        self.assertEqual(len(self.engine.tick()), 1)
        row = self.schedule(sid)
        self.assertEqual((row['status'], row['paused_reason'], row['next_at'], row['occurrence_count'], row['revision']),
                         ('paused', 'finished', None, 2, 1))

    def test_once_fires_once_then_pauses_finished_without_revision_bump(self):
        target = self.now + timedelta(minutes=5)
        sid = self.insert_message_schedule(
            when_json={'kind': 'once', 'at': stamp(target), 'timezone': 'UTC'},
        )
        self.assertEqual(self.engine.tick(), [])
        self.assertEqual(self.schedule(sid)['next_at'], stamp(target))

        self.now = target
        self.assertEqual(self.engine.tick(), [{'broadcast_id': sid, 'occurrence': 1}])
        row = self.schedule(sid)
        self.assertEqual((row['status'], row['paused_reason'], row['next_at'], row['occurrence_count'], row['revision']),
                         ('paused', 'finished', None, 1, 1))
        self.assertEqual(len(self.deliveries(sid)), 1)
        self.assertEqual(self.engine.tick(), [])

    # -- "nothing delivered twice" proofs ------------------------------------------------------------------

    def test_migrated_schedule_waits_for_next_due_at_and_fires_once(self):
        future = '2026-11-22T04:00:00Z'
        sid = self.insert_message_schedule(
            when_json={'kind': 'cron', 'cron': '0 4 * * *', 'timezone': 'UTC'},
            next_at=future,
            last_slot=None,
            legacy_ref=json.dumps({'table': 'broadcasts', 'id': 'b1', 'timezone_was_null': False}),
        )
        self.assertEqual(self.engine.tick(), [])
        self.assertEqual(self.deliveries(sid), [])

        self.now = datetime(2026, 11, 22, 4, 0, 1, tzinfo=timezone.utc)
        self.assertEqual(self.engine.tick(), [{'broadcast_id': sid, 'occurrence': 1}])
        self.assertEqual(self.engine.tick(), [])
        self.assertEqual(len(self.deliveries(sid)), 1)

    def test_pending_deliveries_at_upgrade_are_delivered_once_without_duplicate_claim(self):
        sid = self.insert_message_schedule(
            when_json={'kind': 'cron', 'cron': '0 4 * * *', 'timezone': 'UTC'},
            next_at='2026-11-22T04:00:00Z',
            last_slot=None,
        )
        with self.runtime.database.transaction() as uow:
            insert_pending_deliveries(
                uow.connection,
                broadcast_id=sid,
                sender_id=self.owner,
                delivery='inbox',
                message='Ping workers',
                project_id=None,
                recipients=[{'agent_id': self.worker, 'project_id': None}],
                trigger='schedule',
                scheduled_at='2026-11-22T03:00:00Z',
                created_at=stamp(self.now),
            )
        dispatcher = BroadcastDispatcher(self.runtime, self.runtime.broadcasts, clock=lambda: self.now)
        self.assertEqual(self.engine.tick(), [])
        self.assertEqual(dispatcher.tick(), sid)
        self.assertIsNone(dispatcher.tick())
        deliveries = self.deliveries(sid)
        self.assertEqual([(d['occurrence'], d['state']) for d in deliveries], [(1, 'delivered')])

    def test_manual_count_materializes_once_on_migration_and_delivers_once(self):
        from test_migration_upgrade import WORK_REMOVAL, BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES
        import sqlite3, tempfile
        from pathlib import Path
        from qorqut.extensions import NO_EXTENSIONS
        from qorqut_operations.storage.database import Database
        from qorqut_operations.storage.sqlfunctions import install_sql_functions

        states = upgrade.chain(NO_EXTENSIONS, tables=())
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'ops.sqlite3'
            db = Database(path, assembly=states[upgrade.STATES.index(WORK_REMOVAL)][0])
            db.initialize_target()
            db.close()
            conn = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(conn.close)
            install_sql_functions(conn)
            conn.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('o','human','Owner','now','now')")
            conn.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES('w','agent','Worker','now','now')")
            recips = json.dumps([{'agent_id': 'w', 'project_id': None}])
            timing = json.dumps({'kind': 'once', 'at': '2026-12-01T00:00:00Z', 'next': '2026-12-01T00:00:00Z'})
            conn.execute(
                "INSERT INTO broadcasts(id,project_id,sender_id,name,created_by,delivery,message,recipients_json,"
                "timing_json,status,max_occurrences,occurrence_count,manual_count,next_due_at,revision,created_at,updated_at) "
                "VALUES('b1',NULL,'o','Manual','o','inbox','Hi',?,?, 'active',NULL,0,1,'2026-12-01T00:00:00Z',1,'now','now')",
                (recips, timing),
            )
            res1 = upgrade.apply(conn, NO_EXTENSIONS)
            self.assertEqual(res1['added'][:3], [BROADCASTS_SCHEDULES, REMINDERS_SCHEDULES, ROUTINES_SCHEDULES])
            rows1 = conn.execute('SELECT broadcast_id,occurrence,state,payload_json FROM broadcast_deliveries').fetchall()
            self.assertEqual(len(rows1), 1)
            self.assertEqual((rows1[0][0], rows1[0][1], rows1[0][2]), ('b1', 1, 'pending'))
            self.assertEqual(json.loads(rows1[0][3])['trigger'], 'manual')
            upgrade.revert(conn, NO_EXTENSIONS, to=WORK_REMOVAL)
            self.assertEqual(conn.execute("SELECT manual_count FROM broadcasts WHERE id='b1'").fetchone()[0], 0)
            upgrade.apply(conn, NO_EXTENSIONS)
            rows2 = conn.execute('SELECT broadcast_id,occurrence,state FROM broadcast_deliveries').fetchall()
            self.assertEqual(rows2, [('b1', 1, 'pending')])

    def test_claim_skips_session_recipient(self):
        sid = self.insert_message_schedule(
            when_json={'kind': 'once', 'at': stamp(self.now), 'timezone': 'UTC'}, next_at=stamp(self.now),
            recipients=[{'agent_id': self.worker, 'project_id': None},
                        {'agent_id': self.other.principal_id, 'project_id': None}])
        self.engine.tick()
        self.assertEqual([d['recipient_id'] for d in self.deliveries(sid)], [self.worker])

    def test_dispatcher_due_pass_is_gone(self):
        sid = self.insert_message_schedule(
            when_json={'kind': 'interval', 'every': 5, 'unit': 'minutes', 'at': '2026-11-22T02:00:00Z', 'timezone': 'UTC'},
            next_at='2026-11-22T02:00:00Z',
        )
        dispatcher = BroadcastDispatcher(self.runtime, self.runtime.broadcasts, clock=lambda: self.now)
        self.assertIsNone(dispatcher.tick())
        self.assertEqual(self.deliveries(sid), [])


if __name__ == '__main__':
    unittest.main()
