from qorqut_operations.contracts import DomainError
from qorqut_operations.records import public_ids
from qorqut_operations.records.public_ids import (ALPHABET as TASK_ID_ALPHABET, ATTEMPTS as TASK_ID_ATTEMPTS, LENGTH as TASK_ID_LENGTH,
                                                  allocate as new_task_id, generate, taken)


def register_public_id(connection, identity) -> None:
    """The id of a new Task is its public id, unless a caller chose one of another shape: the host names that later."""
    if public_ids.is_public(identity):
        public_ids.register(connection, "task", identity, identity)


def in_use() -> DomainError:
    # Says nothing of the other Task: the caller may not read its project.
    return DomainError("validation_error", "This Task id is already in use; leave id out to get a new one",
                       field_errors={"id": "already in use"})
