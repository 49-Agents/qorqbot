from .assembly import StorageContribution

OWNER = "operations.queue-indexes"
SCHEMA = (
    """CREATE INDEX apply_receipts_recovery ON apply_receipts(state,signoff_id,created_at,id)
WHERE signoff_id IS NULL AND state IN ('prepared','applying','failed')""",
    "CREATE INDEX resource_claims_application ON resource_claims(apply_id)",
    """CREATE INDEX signoffs_approved_queue ON signoffs(updated_sequence,id)
WHERE state='approved'""",
)
OBJECTS = frozenset(("index", statement.split()[2]) for statement in SCHEMA)

# The seemingly redundant state list lets SQLite choose the partial index without ANALYZE statistics.
RECOVER_PENDING = """SELECT id FROM apply_receipts
WHERE signoff_id IS NULL AND state IN ('prepared','applying','failed')
AND (state IN ('prepared','applying') OR (state='failed'
     AND json_extract(error_json, '$.retryable')=1
     AND EXISTS (SELECT 1 FROM resource_claims WHERE apply_id=apply_receipts.id)))
ORDER BY created_at,id LIMIT ?"""

# What only a start resumes: changes that failed for good but hold claims, so files may be written without their records.
RECOVER_AT_START = """SELECT id FROM apply_receipts
WHERE id IN (SELECT apply_id FROM resource_claims) AND signoff_id IS NULL
AND (state='conflicted' OR (state='failed' AND json_extract(error_json, '$.retryable') IS NOT 1))
ORDER BY created_at,id"""

# Failed changes with claims that nothing resumes while the program runs.
HALF_DONE = """SELECT r.change_set,r.payload_hash,s.category FROM apply_receipts r LEFT JOIN signoffs s ON s.id=r.signoff_id
WHERE r.state IN ('failed','conflicted') AND r.id IN (SELECT apply_id FROM resource_claims)
AND CASE WHEN r.signoff_id IS NULL THEN r.state='conflicted' OR json_extract(r.error_json, '$.retryable') IS NOT 1
    ELSE s.state IS NOT 'approved' END"""


def storage_contribution():
    return StorageContribution(OWNER, schema=SCHEMA, required_tables=frozenset({"apply_receipts", "resource_claims", "signoffs"}))
