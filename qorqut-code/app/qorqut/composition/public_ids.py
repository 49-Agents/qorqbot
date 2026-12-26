import json
import logging

from qorqut_operations.records import public_ids as records

from .stores import store

logger = logging.getLogger(__name__)

OWNER = "public-ids"
TABLE = "public_ids"
TARGET_INDEX = "public_ids_target"
IMMUTABLE_TRIGGER = "public_ids_immutable"
RETAINED_TRIGGER = "public_ids_retained"
SCHEMA = (
    """CREATE TABLE public_ids (
    id TEXT PRIMARY KEY COLLATE NOCASE CHECK(length(id) BETWEEN 5 AND 6),
    kind TEXT NOT NULL CHECK(length(kind) BETWEEN 1 AND 40),
    target TEXT NOT NULL CHECK(length(target) BETWEEN 1 AND 300),
    created_at TEXT NOT NULL,
    UNIQUE(kind,target)
)""",
    f"CREATE INDEX {TARGET_INDEX} ON public_ids(target)",
    *(f"CREATE TRIGGER {trigger} BEFORE {event} ON public_ids\n"
      f"BEGIN SELECT RAISE(ABORT,'A public id is never {done}'); END"
      for trigger, event, done in ((IMMUTABLE_TRIGGER, "UPDATE", "edited"), (RETAINED_TRIGGER, "DELETE", "deleted"))),
)

storage_contribution = store(OWNER, TABLE, ("id",), SCHEMA, mutable=False)


def names(source, pairs):
    """``{internal id: public id}`` of ``(kind, internal id)`` pairs; an id that cannot be named is left out.

    ``source`` is a unit (missing ids are drawn in it when it is writable) or a database."""
    wanted, found = {}, {}
    for kind, identity in pairs:
        if identity:
            wanted.setdefault(identity, kind)

    def read(connection):
        # ``records.registered`` for all in one query: the name of the asked kind, else the oldest that is not a receipt's.
        rows = connection.execute(
            "SELECT target, kind, id FROM public_ids WHERE target IN (SELECT value FROM json_each(?)) ORDER BY created_at, id",
            (json.dumps([identity for identity in wanted if isinstance(identity, str)]),)).fetchall()
        oldest = {target: name for target, kind, name in reversed(rows) if kind != "receipt"}
        return oldest | {target: name for target, kind, name in rows if kind == wanted[target]}

    def draw(connection):
        named = {identity: records.public_for(connection, identity, kind) for identity, kind in wanted.items()}
        return {identity: name for identity, name in named.items() if name is not None}

    if hasattr(source, "connection"):
        found = read(source.connection)
        for identity in found:
            del wanted[identity]
        if not wanted:
            return found
        if getattr(source, "writable", False):
            return found | draw(source.connection)
        source = source.database
        if source is None:
            return found
    try:
        return found | source.write_if_needed(lambda uow: draw(uow.connection), operation="public_ids.names")
    except Exception:
        logger.exception("Public ids could not be named; the internal ids are shown instead")
        return found
