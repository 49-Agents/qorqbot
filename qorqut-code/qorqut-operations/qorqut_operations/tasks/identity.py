"""Task identities: short generated ids from the one public pool, unique across every scope.

A new Task's id is its public id: ``TASK_ID_LENGTH`` characters from ``TASK_ID_ALPHABET``, drawn and checked by the
shared allocator (``qorqut_operations.records.public_ids``) so no record of any kind has it, and registered as the Task's
public id in the transaction that creates it. The length, alphabet and number of draws come from that pool and are kept
there and nowhere else; existing ids keep whatever length they were made with.

Storage keys a Task by ``(project_id, id)`` and holds a unique index on ``id`` alone (``tasks_id_unique``), so one id names
one Task in the whole store. The writer checks first: a generated id that is already used anywhere, archived and moved
Tasks included (and any id a relocation recorded), is drawn again, and a caller-supplied id that is already used anywhere
is refused without saying where (``taken``). Ids compare without regard to case, so a lookup that ignores case never finds
two Tasks for one id. Existing Tasks keep their ids."""

from __future__ import annotations

from qorqut_operations.contracts import DomainError
from qorqut_operations.records import public_ids

TASK_ID_LENGTH = public_ids.LENGTH
TASK_ID_ALPHABET = public_ids.ALPHABET
TASK_ID_ATTEMPTS = public_ids.ATTEMPTS


def generate() -> str:
    """One random candidate id; ``new_task_id`` is the allocator that checks it."""
    return public_ids.generate()


def taken(connection, identity) -> bool:
    """Whether ``identity`` already names something anywhere: a public id of any record, a Task in any scope (Global,
    every project, archived included) or an id a Task move recorded (see ``public_ids.taken``)."""
    return public_ids.taken(connection, identity)


def new_task_id(connection) -> str:
    """A new Task id that no record uses yet, drawn from the shared public pool."""
    return public_ids.allocate(connection)


def register_public_id(connection, identity) -> None:
    """The registry row of a new Task: when its id is one this pool could draw, it is its public id and no second name is
    drawn. A caller-named id of any other shape is named by the startup fill, as every older Task is: a five-character id
    is not a public id of this build (only a store that registered one keeps it)."""
    if public_ids.is_public(identity):
        public_ids.register(connection, "task", identity, identity)


def in_use() -> DomainError:
    """The refusal of a caller-supplied id that another Task already has. It names no scope: the other Task may be in a
    project the caller cannot read."""
    return DomainError("validation_error", "This Task id is already in use; leave id out to get a new one",
                       field_errors={"id": "already in use"})


__all__ = ["TASK_ID_ALPHABET", "TASK_ID_ATTEMPTS", "TASK_ID_LENGTH", "generate", "in_use", "new_task_id",
           "register_public_id", "taken"]
