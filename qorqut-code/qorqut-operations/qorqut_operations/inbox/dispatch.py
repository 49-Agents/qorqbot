"""Drain pending scheduled message deliveries into inboxes."""

from contextlib import nullcontext
from datetime import datetime, timezone
import json

from qorqut_operations.contracts import DomainError, new_id
from .broadcasts import _stamp


def insert_pending_deliveries(connection, *, broadcast_id, sender_id, delivery, message, project_id, recipients,
                              trigger, scheduled_at, created_at):
    """Allocate the next occurrence for ``broadcast_id`` and insert one pending delivery per recipient."""
    occurrence = connection.execute(
        "SELECT coalesce(max(occurrence),0)+1 FROM broadcast_deliveries WHERE broadcast_id=?",
        (broadcast_id,),
    ).fetchone()[0]
    payload = json.dumps({
        "sender_id": sender_id,
        "delivery": delivery,
        "message": message,
        "scope_project_id": project_id,
        "trigger": trigger,
        "scheduled_at": scheduled_at,
    }, sort_keys=True)
    for recipient in recipients:
        connection.execute(
            "INSERT INTO broadcast_deliveries(broadcast_id,occurrence,recipient_id,project_id,"
            "state,payload_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (broadcast_id, occurrence, recipient['agent_id'], recipient['project_id'], 'pending', payload, created_at),
        )
    return occurrence


class BroadcastDispatch:
    def __init__(self, application, database, broadcasts, *, require_authority, stopping, schedule_state=None, clock=lambda: datetime.now(timezone.utc)):
        self.application, self.database, self.broadcasts = application, database, broadcasts
        self.require_authority = require_authority
        self.stopping, self.schedule_state, self.clock = stopping, schedule_state, clock

    def tick(self):
        admission = self.application.writer_admission
        with admission.writer() if admission is not None else nullcontext():
            self.require_authority()
            return self._tick()

    def _tick(self):
        with self.database.read() as uow:
            self.application.ensure_writes_open(uow)
            pending = uow.connection.execute(
                "SELECT broadcast_id,occurrence FROM broadcast_deliveries "
                "WHERE state='pending' ORDER BY created_at,broadcast_id,occurrence LIMIT 1"
            ).fetchone()
        if pending:
            self._deliver(pending["broadcast_id"], pending["occurrence"])
            return pending["broadcast_id"]
        return None

    def _delivery_context(self, payload, delivery, uow):
        if uow.connection.execute(
                "SELECT 1 FROM agent_profiles WHERE agent_id=? AND json_extract(profile_json, '$.role.id')='session'",
                (delivery['recipient_id'],)).fetchone():
            raise DomainError('forbidden', 'sessions do not receive scheduled messages')
        app = self.application
        ctx = app.policy.context_for(payload['sender_id'], project_id=payload['scope_project_id'],
                                     review_project_id=None, uow=uow)
        descriptor = app.registry.get('schedules_message_set')
        namespace = 'global' if payload['scope_project_id'] is None else 'project:' + payload['scope_project_id']
        decision = app.authorize(ctx, descriptor, [], uow, namespace=namespace)
        if decision.mode != 'allow':
            raise DomainError('forbidden', 'Sender no longer has permission to deliver this broadcast')
        self.broadcasts._current_sender(ctx, uow)
        self.broadcasts._authorized_recipient(ctx, delivery['recipient_id'], delivery['project_id'], uow)
        return ctx

    @staticmethod
    def _finish(uow, delivery, state, now, *, message_id=None, detail=None, prior='pending'):
        uow.connection.execute("UPDATE broadcast_deliveries SET state=?,message_id=?,detail=?,finished_at=? "
            "WHERE broadcast_id=? AND occurrence=? AND recipient_id=? AND state=?", (state, message_id, detail, now,
            delivery['broadcast_id'], delivery['occurrence'], delivery['recipient_id'], prior))

    def _deliver(self, broadcast_id, occurrence):
        with self.database.read() as uow:
            pending = [dict(x) for x in uow.connection.execute("SELECT * FROM broadcast_deliveries WHERE "
                "broadcast_id=? AND occurrence=? AND state='pending' ORDER BY recipient_id", (broadcast_id, occurrence))]
        for delivery in pending:
            if self.stopping():
                return
            payload = json.loads(delivery['payload_json'])
            with self.database.transaction(operation="inbox_dispatch.deliver_record") as uow:
                self.application.ensure_writes_open(uow)
                current = uow.connection.execute("SELECT state FROM broadcast_deliveries WHERE broadcast_id=? "
                    "AND occurrence=? AND recipient_id=?", (broadcast_id, occurrence, delivery['recipient_id'])).fetchone()
                if not current or current['state'] != 'pending':
                    continue
                if self.schedule_state is None:
                    raise TypeError('BroadcastDispatch requires a schedule_state callback')
                state = self.schedule_state(uow, broadcast_id)
                if state is None or state == 'ended':
                    self._finish(uow, delivery, 'denied', _stamp(self.clock()), detail='Cancelled before delivery')
                    continue
                try:
                    ctx = self._delivery_context(payload, delivery, uow)
                except DomainError as exc:
                    self._finish(uow, delivery, 'denied', _stamp(self.clock()), detail=exc.message)
                    continue
                if payload['delivery'] != 'inbox':
                    self._finish(uow, delivery, 'denied', _stamp(self.clock()), detail='scheduled terminal input was removed')
                    continue
                self._inbox(payload, delivery, uow)

    def _inbox(self, payload, delivery, uow):
        identity, now = new_id(), _stamp(self.clock())
        uow.actor_id = payload['sender_id']
        event = uow.connection.execute("INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,created_at) "
            "VALUES(?,?,?,?,?,?,?)", (delivery['project_id'], 'agent_messages', identity, payload['sender_id'],
            'direct_message', payload['message'][:160], now)).lastrowid
        uow.connection.execute("INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,created_at,current_sender_id,current_recipient_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (identity, event, delivery['project_id'], payload['sender_id'], delivery['recipient_id'],
            None, identity, payload['message'], now, payload['sender_id'], delivery['recipient_id']))
        uow.connection.execute("INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)", (delivery['recipient_id'], event))
        self._finish(uow, delivery, 'delivered', now, message_id=identity)
