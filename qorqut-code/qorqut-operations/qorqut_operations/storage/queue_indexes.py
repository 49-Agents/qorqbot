"""Optional, explicitly migrated indexes for durable application queue reads."""
from .assembly import StorageContribution

OWNER = 'operations.queue-indexes'
SCHEMA = (
    """CREATE INDEX apply_receipts_recovery ON apply_receipts(state,signoff_id,created_at,id)
WHERE signoff_id IS NULL AND state IN ('prepared','applying','failed')""",
    "CREATE INDEX resource_claims_application ON resource_claims(apply_id)",
    """CREATE INDEX signoffs_approved_queue ON signoffs(updated_sequence,id)
WHERE state='approved'""",
)
OBJECTS = frozenset({('index', 'apply_receipts_recovery'), ('index', 'resource_claims_application'),
                     ('index', 'signoffs_approved_queue')})

# The explicit state bound and both equality columns let SQLite prefer this
# queue index over the unique signoff_id index, even without ANALYZE statistics
# (many settled receipts have NULL signoff_id). Sorting only pending candidates
# is cheaper than loading every historical receipt. The remaining predicate
# preserves retryability and resource-claim requirements exactly.
RECOVER_PENDING = """SELECT id FROM apply_receipts
WHERE signoff_id IS NULL AND state IN ('prepared','applying','failed')
AND (state IN ('prepared','applying') OR (state='failed'
     AND json_extract(error_json, '$.retryable')=1
     AND EXISTS (SELECT 1 FROM resource_claims WHERE apply_id=apply_receipts.id)))
ORDER BY created_at,id LIMIT ?"""

# What a start takes up besides RECOVER_PENDING: a change that failed for good by its saved error, but still holds its claims, so
# its files are written and its records are not. The two never name the same change. The claims are few, so they are read first.
RECOVER_AT_START = """SELECT id FROM apply_receipts
WHERE id IN (SELECT apply_id FROM resource_claims) AND signoff_id IS NULL
AND (state='conflicted' OR (state='failed' AND json_extract(error_json, '$.retryable') IS NOT 1))
ORDER BY created_at,id"""

# A change that failed, still holds its claims, and is taken up by nothing while Qorqbot runs: neither by RECOVER_PENDING nor, for
# a change of a signoff, by the worker that applies approved ones. A start takes it up.
HALF_DONE = """SELECT r.change_set,r.payload_hash,s.category FROM apply_receipts r LEFT JOIN signoffs s ON s.id=r.signoff_id
WHERE r.state IN ('failed','conflicted') AND r.id IN (SELECT apply_id FROM resource_claims)
AND CASE WHEN r.signoff_id IS NULL THEN r.state='conflicted' OR json_extract(r.error_json, '$.retryable') IS NOT 1
    ELSE s.state IS NOT 'approved' END"""


def storage_contribution():
    return StorageContribution(OWNER, {}, schema=SCHEMA,
        required_tables=frozenset({'apply_receipts', 'resource_claims', 'signoffs'}))
