from qorqut import retired_operations
from qorqut_operations.contracts import ChangeSet, DomainError, canonical_hash, plain
from qorqut_operations.storage.repositories import decode_row

_OF_JOB = "state='applied' AND json_extract(apply_result_json,'$.data.job_id')=?"


def approved_send_plan(job, args, operation, uow):
    denied = DomainError('forbidden', 'This send job is not backed by an exact owner-approved Signoff')
    stored = retired_operations.names(operation)
    rows = uow.connection.execute(
        f"SELECT * FROM signoffs WHERE operation_name IN ({','.join('?' * len(stored))}) AND {_OF_JOB}",
        (*stored, job['id'])).fetchall()
    if len(rows) != 1:
        raise denied
    row = decode_row(rows[0])
    owner = (uow.repository('installation').get('service') or {}).get('owner_principal_id')
    decision = row['decision_json'] or {}
    if not (row['category'] == 'internal_change' and row['review_scope_kind'] == 'global'
            and row['proposer_principal_id'] == job['initiated_by_principal_id'] and not row['superseded_by_id']
            and decision.get('kind') == 'approve' and 'authority' not in decision
            and owner and decision.get('by') == owner):
        raise denied
    plan = ChangeSet.from_bytes(row['change_set'], expected_hash=row['payload_hash'])
    changes = [change for change in plan.changes
               if change.resource.resource_type == 'jobs' and change.resource.resource_id == job['id']]
    if (len(changes) != 1 or plan.operation_name not in stored
            or canonical_hash(plain(changes[0].values.get('arguments_json'))) != canonical_hash(plain(args))
            or changes[0].values.get('kind') != job['kind']):
        raise denied
    return plan


def approved_at(job, uow):
    row = uow.connection.execute(
        "SELECT json_extract(decision_json,'$.at') FROM signoffs "
        f"WHERE json_extract(decision_json,'$.kind')='approve' AND {_OF_JOB}", (job['id'],)).fetchone()
    if row is None:
        raise DomainError('forbidden', 'This job is not backed by an approved Signoff')
    return row[0]
