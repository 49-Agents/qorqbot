"""The outbound attempt record, for any channel: find the unsettled attempt, begin, settle or mark unknown.

Every function but the three about running calls takes the SQLite connection of the caller's unit, so the caller decides
what commits together. Looking for an unsettled attempt and beginning one belong in one write unit: two calls with the
same content then cannot both begin."""
import threading

from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import DomainError, new_id

UNSETTLED = ('in_flight', 'unknown')
# The attempts whose provider call is running in this process now. An ``in_flight`` row that is not here was left by a
# call that ended without settling it (a crash), so its result is unknown.
_running: set[str] = set()
_lock = threading.Lock()


def hold(attempt_id):
    with _lock:
        _running.add(attempt_id)


def release(attempt_id):
    with _lock:
        _running.discard(attempt_id)


def running(attempt_id):
    with _lock:
        return attempt_id in _running


def find_unsettled(connection, channel, target, content_hash):
    """The oldest unsettled attempt for this content, as ``{"id", "request_key", "state"}``, or None."""
    row = connection.execute(
        "SELECT id, request_key, state FROM outbound_attempts WHERE channel=? AND target=? AND content_hash=? "
        "AND state IN (?,?) ORDER BY created_at, id LIMIT 1", (channel, target, content_hash, *UNSETTLED)).fetchone()
    return dict(row) if row else None


def begin(connection, *, channel, target, operation, request_key, content_hash, principal_id, task_id=None):
    """Record an ``in_flight`` attempt and return its id.

    ``request_key`` is unique per channel. A settled attempt under it is reopened for this call; an unsettled one is for
    other content (the same content is found by ``find_unsettled``) and keeps its record."""
    values = {"target": target, "operation": operation, "content_hash": content_hash, "state": "in_flight",
              "principal_id": principal_id, "task_id": task_id, "provider_ref": None, "updated_at": timestamp()}
    row = connection.execute("SELECT id, state FROM outbound_attempts WHERE channel=? AND request_key=?",
                             (channel, request_key)).fetchone()
    if row is None:
        attempt_id = new_id()
        values.update(id=attempt_id, channel=channel, request_key=request_key, created_at=values["updated_at"])
        connection.execute(f"INSERT INTO outbound_attempts({','.join(values)}) VALUES({','.join('?' * len(values))})",
                           tuple(values.values()))
        return attempt_id
    if row["state"] in UNSETTLED:
        raise DomainError("idempotency_conflict",
                          f"That request key belongs to outbound attempt {row['id']}, which has other content and no "
                          "known result. Use a new idempotency key")
    connection.execute(f"UPDATE outbound_attempts SET {','.join(name + '=?' for name in values)} WHERE id=?",
                       (*values.values(), row["id"]))
    return row["id"]


def settle(connection, attempt_id, state, provider_ref=None):
    """Close an attempt as ``succeeded`` or ``failed``."""
    if state not in ("succeeded", "failed"):
        raise ValueError("An attempt settles as succeeded or failed")
    connection.execute("UPDATE outbound_attempts SET state=?, provider_ref=?, updated_at=? WHERE id=?",
                       (state, provider_ref, timestamp(), attempt_id))


def mark_unknown(connection, attempt_id):
    connection.execute("UPDATE outbound_attempts SET state='unknown', updated_at=? WHERE id=?",
                       (timestamp(), attempt_id))
