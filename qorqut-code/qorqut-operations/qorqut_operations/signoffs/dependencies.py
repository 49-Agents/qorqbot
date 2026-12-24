"""Reopen an owner-input clause when the thing it waits on ends.

A ``waiting`` disposition is ``{clause_id, kind: 'waiting', ref: {type, id}}``; one that also names an ``outcome_id``
is tracked by that open Task outcome, so only an end without a result reopens it. Reopening replaces the entry with the
internal ``reopened`` marker (never a caller's decision) and publishes one inbox event, all in the caller's
transaction. Only the first end counts: a target that had already ended calls nothing.

A superseded Signoff has not ended: the last one of its chain is judged, and its end reaches the entries that wait on
any earlier one.

A submission keeps its entries in its own state; an owner note, private thread or chat message keeps them in the intake
ledger. ``reopen_message`` reopens the latter for any reason.
"""
import json

from qorqut_operations.contracts import utc_now
from qorqut_operations.discussion.events import emit_event
from qorqut_operations.inbox.intake_ledger import LEDGER_EVENT, IntakeLedger

REOPENED = 'reopened'
EVENT_TYPE = 'dependency_ended'
SUMMARY = 'Something this input was waiting on has ended. The input needs attention.'


def end_of(ref_type, row):
    """None while the target has not ended (a deleted one is ``row`` None), else whether it ended well."""
    if row is None:
        return False
    if ref_type == 'signoff':
        if row['superseded_by_id']:
            return None
        if row['state'] in ('cancelled', 'rejected', 'conflicted', 'failed'):
            return False
        return True if row['state'] in ('answered', 'applied') else None
    if ref_type == 'task':
        if row['status'] == 'done':
            return True
        return False if row['status'] == 'cancelled' or row.get('archived') else None
    return {'satisfied': True, 'waived': False}.get(row['state'])


def note_write(uow, ref_type, ref_id, before, after):
    """Call ``dependency_ended`` when one write moved an existing target from not ended to ended."""
    if end_of(ref_type, before) is not None:
        return
    good = end_of(ref_type, after)
    if good is not None:
        dependency_ended(uow, ref_type=ref_type, ref_id=ref_id, good=good, actor_id=None)


def dependency_ended(uow, *, ref_type, ref_id, good, actor_id):
    """Reopen every clause waiting on this target and return them as ``(input ID, clause_id)``.

    The event is published without an actor, so the agent whose own write ended the target still receives it.
    """
    uow.require_write()
    if 'signoff_submission_state' not in uow.database.assembly.tables:
        return []  # A composition without owner intake has nothing waiting.
    ref_ids = _chain(uow, ref_id) if ref_type == 'signoff' else (ref_id,)
    ended_at = utc_now()
    reopened = []
    for record in _waiting_on(uow, ref_type, ref_ids):
        reopened.extend(_reopen(uow, record, ref_type, ref_ids, good, ended_at))
    for row in _messages_waiting_on(uow, ref_type, ref_ids):
        reopened.extend(reopen_message(uow, row, lambda entry: _ends(entry, ref_type, ref_ids, good), ended_at))
    return reopened


def _chain(uow, signoff_id):
    """This Signoff and every earlier one it replaced. UNION keeps each id once, so a loop in the data ends the walk."""
    return tuple(row[0] for row in uow.connection.execute(
        'WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT s.supersedes_id FROM signoffs s JOIN chain c ON s.id=c.id '
        'WHERE s.supersedes_id IS NOT NULL) SELECT id FROM chain', (signoff_id,)))


def _waiting(entry, ref_type, ref_ids):
    ref = entry.get('ref') or {}
    return entry['kind'] == 'waiting' and ref.get('type') == ref_type and ref.get('id') in ref_ids


def _ends(entry, ref_type, ref_ids, good):
    """Whether this end reopens ``entry``: an entry with its own open outcome stays recorded when the target ended well."""
    return _waiting(entry, ref_type, ref_ids) and not (good and entry.get('outcome_id'))


def _messages_waiting_on(uow, ref_type, ref_ids):
    """The ledger rows with a waiting entry on one of these targets."""
    if 'intake_ledger' not in uow.database.assembly.tables:
        return []
    found = uow.connection.execute(
        'SELECT source_kind,source_id FROM intake_ledger l WHERE EXISTS '
        "(SELECT 1 FROM json_each(l.dispositions_json) d WHERE json_extract(d.value,'$.kind')='waiting' "
        "AND json_extract(d.value,'$.ref.type')=? AND json_extract(d.value,'$.ref.id') IN (SELECT value FROM json_each(?))) "
        'ORDER BY source_kind,source_id', (ref_type, json.dumps(ref_ids))).fetchall()
    return [IntakeLedger(uow).get(tuple(row)) for row in found]


def reopen_message(uow, row, ends, ended_at, *, event_type=EVENT_TYPE, summary=SUMMARY):
    """Reopen the entries of one ledger row that ``ends`` picks, and tell the current Ordubashy with one event. The event
    names the message, so it is read and resolved like the one that first brought it."""
    clauses = [entry['clause_id'] for entry in row['dispositions_json'] or () if ends(entry)]
    if not clauses:
        return []
    IntakeLedger(uow).save(row, {'handled_at': None, 'dispositions_json': [
        {'clause_id': entry['clause_id'], 'kind': REOPENED, 'was': entry, 'ended_at': ended_at}
        if entry['clause_id'] in clauses else entry for entry in row['dispositions_json']]}, row['revision'])
    coordinator = uow.repository('installation').get('service')['management_coordinator_id']
    emit_event(uow, project_id=None, source_type=LEDGER_EVENT, source_id=row['source_id'], source_revision=None, actor_id=None,
               event_type=event_type, summary=summary, required=[coordinator] if coordinator else [])
    return [(row['source_id'], clause) for clause in clauses]


def _waiting_on(uow, ref_type, ref_ids):
    """The stored records with a waiting entry on one of these targets."""
    found = uow.connection.execute(
        'SELECT submission_id,status,event_id,dispositions_json FROM signoff_submission_state s WHERE EXISTS '
        "(SELECT 1 FROM json_each(s.dispositions_json) d WHERE json_extract(d.value,'$.kind')='waiting' "
        "AND json_extract(d.value,'$.ref.type')=? AND json_extract(d.value,'$.ref.id') IN (SELECT value FROM json_each(?))) "
        'ORDER BY submission_id', (ref_type, json.dumps(ref_ids))).fetchall()
    return [dict(row) for row in found]


def _reopen(uow, record, ref_type, ref_ids, good, ended_at):
    """Reopen one record's matching entries and publish its one event."""
    entries, clauses = [], []
    for entry in json.loads(record['dispositions_json']):
        if _ends(entry, ref_type, ref_ids, good):
            clauses.append((record['submission_id'], entry['clause_id']))
            entry = {'clause_id': entry['clause_id'], 'kind': REOPENED, 'was': entry, 'ended_at': ended_at}
        entries.append(entry)
    if not clauses:
        return []
    uow.connection.execute('UPDATE signoff_submission_state SET dispositions_json=? WHERE submission_id=?',
                           (json.dumps(entries), record['submission_id']))
    if record['status'] == 'handled':
        uow.connection.execute("UPDATE signoff_submission_state SET status='pending',handled_at=NULL,claimed_by=NULL,"
                               'lease_until=NULL,blocker=NULL WHERE submission_id=?', (record['submission_id'],))
    source = uow.connection.execute(
        'SELECT e.project_id,s.id,s.status_revision FROM inbox_events e, signoff_submissions u '
        'JOIN signoffs s ON s.id=u.signoff_id WHERE e.id=? AND u.id=?',
        (record['event_id'], record['submission_id'])).fetchone()
    if source is not None:
        recipients = [row[0] for row in uow.connection.execute(
            'SELECT agent_id FROM inbox_deliveries WHERE event_id=?', (record['event_id'],))]
        emit_event(uow, project_id=source['project_id'], source_type='signoffs', source_id=source['id'],
                   source_revision=source['status_revision'], actor_id=None, event_type=EVENT_TYPE, summary=SUMMARY,
                   required=recipients)
    return clauses
