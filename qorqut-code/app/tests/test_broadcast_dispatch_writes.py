"""The broadcast dispatcher's check on a real store: pending-only drain and schedule status gating."""
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.application.engine import Application
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.inbox.dispatch import insert_pending_deliveries
from qorqut_operations.storage.database import Database

from qorqut.composition.assembly import host_assembly
from qorqut.inbox.broadcasts import BroadcastDispatcher
from qorqut.service.changes import ChangeFeed

from background_fixture import WriteUnits, rows

NOW = datetime(2026, 11, 1, 9, 0, 30, tzinfo=timezone.utc)
STAMP = '2026-11-01T09:00:30Z'


def refuse(*args, **kwargs):
    raise DomainError('forbidden', 'The sender no longer reaches this recipient')


class BroadcastDispatchWrites(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.database = Database(Path(folder.name) / 'operations.sqlite', assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.database.close)
        self.sender, self.recipient = new_id(), new_id()
        with self.database.transaction() as uow:
            for identity in (self.sender, self.recipient):
                uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': 'agent'})
        # Delivery itself is out of scope here: the sender's context is refused, so an authorized check produces ``denied``.
        application = NS(writer_admission=None, ensure_writes_open=Application.ensure_writes_open,
                         policy=NS(context_for=refuse))
        runtime = NS(application=application, database=self.database, require_authority=lambda: None)
        self.dispatcher = BroadcastDispatcher(runtime, broadcasts=None, clock=lambda: NOW)
        self.units = WriteUnits(self.database)

    def broadcast(self, *, status='active', next_at='2026-11-01T08:00:00Z', with_schedule=True,
                  with_pending=False, delivery_created_at=STAMP):
        identity = new_id()
        when = {'kind': 'interval', 'every': 1, 'unit': 'hours', 'at': '2026-11-01T08:00:00Z', 'timezone': 'UTC'}
        with self.database.transaction() as uow:
            uow.connection.execute(
                'INSERT INTO broadcasts(id,project_id,sender_id,created_by,delivery,message,recipients_json,created_at) '
                "VALUES(?,NULL,?,?,'inbox','A synthetic message',?,?)",
                (identity, self.sender, self.sender, json.dumps([{'agent_id': self.recipient, 'project_id': None}]), STAMP),
            )
            if with_schedule:
                uow.connection.execute(
                    'INSERT INTO schedules(id,scope,project_id,name,created_by,created_at,updated_by,updated_at,'
                    'when_json,next_at,action_kind,action_ref_json,status) '
                    "VALUES(?,'global',NULL,'Example',?,?,?, ?,?,?,'message',?,?)",
                    (identity, self.sender, STAMP, self.sender, STAMP,
                     json.dumps(when), next_at, json.dumps({'broadcast_id': identity}), status),
                )
            if with_pending:
                insert_pending_deliveries(
                    uow.connection,
                    broadcast_id=identity,
                    sender_id=self.sender,
                    delivery='inbox',
                    message='A synthetic message',
                    project_id=None,
                    recipients=[{'agent_id': self.recipient, 'project_id': None}],
                    trigger='schedule',
                    scheduled_at='2026-11-01T09:00:00Z',
                    created_at=delivery_created_at,
                )
        self.units.take()
        return identity

    def deliveries(self):
        return rows(self.database, 'SELECT broadcast_id,occurrence,recipient_id,state,detail FROM broadcast_deliveries')

    def test_an_idle_check_with_due_schedule_finds_no_pending_deliveries_and_writes_nothing(self):
        self.broadcast(status='active', next_at='2026-11-01T08:00:00Z', with_pending=False)
        self.assertIsNone(self.dispatcher.tick())
        self.assertEqual(self.deliveries(), [])
        # Due claiming moved to ScheduleEngine; the dispatcher opens no write unit when nothing is pending.
        self.assertEqual(self.units.take(), ([], []))

    def test_pending_delivery_with_active_or_paused_schedule_is_processed(self):
        active_id = self.broadcast(status='active', with_pending=True, delivery_created_at='2026-11-01T09:00:10Z')
        paused_id = self.broadcast(status='paused', next_at=None, with_pending=True, delivery_created_at='2026-11-01T09:00:20Z')
        self.assertEqual(self.dispatcher.tick(), active_id)
        self.assertEqual(self.dispatcher.tick(), paused_id)
        self.assertIsNone(self.dispatcher.tick())
        self.assertEqual(
            self.deliveries(),
            [
                {'broadcast_id': active_id, 'occurrence': 1, 'recipient_id': self.recipient,
                 'state': 'denied', 'detail': 'The sender no longer reaches this recipient'},
                {'broadcast_id': paused_id, 'occurrence': 1, 'recipient_id': self.recipient,
                 'state': 'denied', 'detail': 'The sender no longer reaches this recipient'},
            ],
        )

    def test_ended_or_missing_schedule_denies_pending_delivery(self):
        ended_id = self.broadcast(status='ended', next_at=None, with_pending=True, delivery_created_at='2026-11-01T09:00:10Z')
        missing_id = self.broadcast(with_schedule=False, with_pending=True, delivery_created_at='2026-11-01T09:00:20Z')
        self.assertEqual(self.dispatcher.tick(), ended_id)
        self.assertEqual(self.dispatcher.tick(), missing_id)
        self.assertEqual(
            self.deliveries(),
            [
                {'broadcast_id': ended_id, 'occurrence': 1, 'recipient_id': self.recipient,
                 'state': 'denied', 'detail': 'Cancelled before delivery'},
                {'broadcast_id': missing_id, 'occurrence': 1, 'recipient_id': self.recipient,
                 'state': 'denied', 'detail': 'Cancelled before delivery'},
            ],
        )

    def test_session_recipient_is_denied_on_delivery(self):
        identity = self.broadcast(with_pending=True)
        with self.database.transaction() as uow:
            uow.connection.execute("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,status,profile_json,created_at,updated_at) VALUES(?,?,?,?,'active',?,?,?)",
                                   (self.recipient, self.recipient, 'Session', '/session', json.dumps({'role': {'id': 'session'}}), STAMP, STAMP))
        self.assertEqual(self.dispatcher.tick(), identity)
        delivery, = self.deliveries()
        self.assertEqual((delivery['state'], delivery['detail']),
                         ('denied', 'sessions do not receive scheduled messages'))

    def test_an_idle_check_is_refused_during_maintenance(self):
        with self.database.transaction() as uow:
            uow.repository('maintenance_state').insert({'id': 'service', 'state': 'closed', 'message': 'closed for a test'})
        with self.assertRaises(DomainError) as raised:
            self.dispatcher.tick()
        self.assertEqual(raised.exception.code, 'maintenance')


if __name__ == '__main__':
    unittest.main()
