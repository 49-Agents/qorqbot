"""One proof that an outbound job contains the exact effect the installation owner approved."""
from qorqut import retired_operations
from qorqut_operations.contracts import ChangeSet, DomainError, canonical_hash, plain
from qorqut_operations.storage.repositories import decode_row


def approved_send_plan(job, args, operation, uow):
    """The one applied Signoff the owner approved for ``job``. ``operation`` is the send's tool; the Signoff may be stored
    under the name the tool had before it was renamed, so both names are looked for."""
    denied = DomainError('forbidden', 'This send job is not backed by an exact owner-approved Signoff')
    stored = retired_operations.names(operation)
    rows = uow.connection.execute(
        "SELECT * FROM signoffs WHERE operation_name IN (" + ','.join('?' for _ in stored) + ") AND state='applied' "
        "AND json_extract(apply_result_json,'$.data.job_id')=?", (*stored, job['id'])).fetchall()
    if len(rows) != 1:
        raise denied
    row = decode_row(rows[0])
    owner = (uow.repository('installation').get('service') or {}).get('owner_principal_id')
    decision = row['decision_json'] or {}
    if (row['category'] != 'internal_change' or row['review_scope_kind'] != 'global'
            or row['proposer_principal_id'] != job['initiated_by_principal_id'] or row['superseded_by_id']
            or decision.get('kind') != 'approve' or 'authority' in decision or not owner or decision.get('by') != owner):
        raise denied
    plan = ChangeSet.from_bytes(row['change_set'], expected_hash=row['payload_hash'])
    changes = [change for change in plan.changes if change.resource.resource_type == 'jobs'
               and change.resource.resource_id == job['id']]
    if (len(changes) != 1 or plan.operation_name not in stored
            or canonical_hash(plain(changes[0].values.get('arguments_json'))) != canonical_hash(plain(args))
            or changes[0].values.get('kind') != job['kind']):
        raise denied
    return plan


def approved_at(job, uow):
    """When the owner approved the Signoff behind ``job``. An action whose provider asks for that moment takes it from here:
    it does not exist while the card is made, so neither its arguments nor the card can hold it."""
    row = uow.connection.execute(
        "SELECT json_extract(decision_json,'$.at') FROM signoffs WHERE state='applied' AND json_extract(decision_json,'$.kind')='approve' "
        "AND json_extract(apply_result_json,'$.data.job_id')=?", (job['id'],)).fetchone()
    if row is None:
        raise DomainError('forbidden', 'This job is not backed by an approved Signoff')
    return row[0]
