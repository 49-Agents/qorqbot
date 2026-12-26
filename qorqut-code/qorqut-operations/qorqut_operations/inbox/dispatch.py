"""Scheduled messages: the schedule queues one delivery for each recipient, and ``BroadcastDispatch`` drains them into the inboxes."""

from contextlib import nullcontext
from datetime import datetime, timezone
import json

from qorqut_operations.contracts import DomainError
from qorqut_operations.records.locate import namespace
from .broadcasts import _stamp
from .messages import store_message

OF_OCCURRENCE = "broadcast_id=? AND occurrence=?"


def insert_pending_deliveries(connection, *, broadcast_id, sender_id, delivery, message, project_id, recipients, trigger, scheduled_at,
                              created_at):
    """Returns the number of the new occurrence."""
    occurrence, = connection.execute("SELECT coalesce(max(occurrence),0)+1 FROM broadcast_deliveries WHERE broadcast_id=?",
                                     (broadcast_id,)).fetchone()
    payload = json.dumps({"sender_id": sender_id, "delivery": delivery, "message": message, "scope_project_id": project_id,
                          "trigger": trigger, "scheduled_at": scheduled_at}, sort_keys=True)
    connection.executemany(
        "INSERT INTO broadcast_deliveries(broadcast_id,occurrence,recipient_id,project_id,state,payload_json,created_at) "
        "VALUES(?,?,?,?,'pending',?,?)",
        [(broadcast_id, occurrence, to["agent_id"], to["project_id"], payload, created_at) for to in recipients])
    return occurrence


class BroadcastDispatch:
    """The host supplies ``require_authority()``, which raises where this process may not deliver, ``stopping()``, and
    ``schedule_state(uow, broadcast_id)``: None for a schedule that is gone, or ``ended``."""

    def __init__(self, application, database, broadcasts, *, require_authority, stopping, schedule_state=None,
                 clock=lambda: datetime.now(timezone.utc)):
        self.application, self.database, self.broadcasts = application, database, broadcasts
        self.require_authority, self.stopping, self.schedule_state, self.clock = require_authority, stopping, schedule_state, clock

    def tick(self):
        """Delivers the oldest occurrence that waits and returns its broadcast id, or None."""
        admission = self.application.writer_admission
        with admission.writer() if admission is not None else nullcontext():
            self.require_authority()
            with self.database.read() as uow:
                self.application.ensure_writes_open(uow)
                first = uow.connection.execute("SELECT broadcast_id,occurrence FROM broadcast_deliveries WHERE state='pending' "
                                               "ORDER BY created_at,broadcast_id,occurrence LIMIT 1").fetchone()
                waiting = uow.connection.execute(f"SELECT * FROM broadcast_deliveries WHERE {OF_OCCURRENCE} AND state='pending' "
                                                 "ORDER BY recipient_id", tuple(first)).fetchall() if first else ()
            for delivery in waiting:
                if self.stopping():
                    break
                with self.database.transaction(operation="inbox_dispatch.deliver_record") as uow:
                    self._deliver(delivery, uow)
        return first and first["broadcast_id"]

    def _deliver(self, delivery, uow):
        self.application.ensure_writes_open(uow)
        where, key = f"{OF_OCCURRENCE} AND recipient_id=? AND state='pending'", (
            delivery["broadcast_id"], delivery["occurrence"], delivery["recipient_id"])
        if not uow.connection.execute(f"SELECT 1 FROM broadcast_deliveries WHERE {where}", key).fetchone():
            return
        if self.schedule_state is None:
            raise TypeError("BroadcastDispatch requires a schedule_state callback")
        payload, message_id, refusal = json.loads(delivery["payload_json"]), None, "Cancelled before delivery"
        if self.schedule_state(uow, delivery["broadcast_id"]) not in (None, "ended"):
            refusal = self._refusal(payload, delivery, uow)
        now = _stamp(self.clock())
        if refusal is None:
            uow.actor_id = payload["sender_id"]
            message_id = store_message(uow, project_id=delivery["project_id"], sender_id=payload["sender_id"],
                                       recipient_id=delivery["recipient_id"], body=payload["message"], at=now)
        uow.connection.execute(f"UPDATE broadcast_deliveries SET state=?,message_id=?,detail=?,finished_at=? WHERE {where}",
                               ("denied" if message_id is None else "delivered", message_id, refusal, now, *key))

    def _refusal(self, payload, delivery, uow):
        """Why the sender may not deliver this now, or None."""
        application, project_id = self.application, payload["scope_project_id"]
        try:
            if uow.connection.execute("SELECT 1 FROM agent_profiles WHERE agent_id=? AND json_extract(profile_json,'$.role.id')='session'",
                                      (delivery["recipient_id"],)).fetchone():
                raise DomainError("forbidden", "sessions do not receive scheduled messages")
            ctx = application.policy.context_for(payload["sender_id"], project_id=project_id, review_project_id=None, uow=uow)
            descriptor = application.registry.get("schedules_message_set")
            decision = application.authorize(ctx, descriptor, [], uow, namespace=namespace(project_id))
            if decision.mode != "allow":
                raise DomainError("forbidden", "Sender no longer has permission to deliver this broadcast")
            self.broadcasts._current_sender(ctx, uow)
            self.broadcasts._authorized_recipient(ctx, delivery["recipient_id"], delivery["project_id"], uow)
        except DomainError as error:
            return error.message
        return None if payload["delivery"] == "inbox" else "scheduled terminal input was removed"
