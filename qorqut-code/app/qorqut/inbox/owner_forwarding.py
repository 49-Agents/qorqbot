import uuid

NOTICE_SUMMARY = 'Owner message to a worker'
NAMESPACE = uuid.UUID('4f0d6d5e-8f55-4c4e-9c5a-6a1e0b3f2d17')


def forwarded_id(kind, source_id, manager_id):
    """Derived, so the primary key alone prevents a second copy."""
    return str(uuid.uuid5(NAMESPACE, ':'.join((kind, source_id, manager_id))))
