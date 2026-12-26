import threading

from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import DomainError, new_id

UNSETTLED = ("in_flight", "unknown")
# Attempts whose provider call this process is making now; any other in_flight row was left by a call that crashed.
_running = set()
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
    """The oldest unsettled attempt (id, request_key, state); call it in the write unit that begins a new one."""
    row = connection.execute(
        "SELECT id, request_key, state FROM outbound_attempts WHERE channel=? AND target=? AND content_hash=? "
        "AND state IN (?,?) ORDER BY created_at, id LIMIT 1", (channel, target, content_hash, *UNSETTLED)).fetchone()
    return dict(row) if row else None


def _update(connection, attempt_id, **values):
    connection.execute(f"UPDATE outbound_attempts SET {', '.join(f'{name}=?' for name in values)}, updated_at=? WHERE id=?",
                       (*values.values(), timestamp(), attempt_id))


def begin(connection, *, channel, target, operation, request_key, content_hash, principal_id, task_id=None):
    """Records an in_flight attempt and returns its id; a settled attempt under the same request key is reopened."""
    values = dict(target=target, operation=operation, content_hash=content_hash, state="in_flight",
                  principal_id=principal_id, task_id=task_id, provider_ref=None)
    row = connection.execute("SELECT id, state FROM outbound_attempts WHERE channel=? AND request_key=?",
                             (channel, request_key)).fetchone()
    if row is None:
        now = timestamp()
        values.update(id=new_id(), channel=channel, request_key=request_key, created_at=now, updated_at=now)
        connection.execute(f"INSERT INTO outbound_attempts({','.join(values)}) VALUES({','.join('?' * len(values))})",
                           tuple(values.values()))
        return values["id"]
    if row["state"] in UNSETTLED:
        raise DomainError("idempotency_conflict",
                          f"That request key belongs to outbound attempt {row['id']}, which has other content and no "
                          "known result. Use a new idempotency key")
    _update(connection, row["id"], **values)
    return row["id"]


def settle(connection, attempt_id, state, provider_ref=None):
    if state not in ("succeeded", "failed"):
        raise ValueError("An attempt settles as succeeded or failed")
    _update(connection, attempt_id, state=state, provider_ref=provider_ref)


def mark_unknown(connection, attempt_id):
    _update(connection, attempt_id, state="unknown")
