"""Host-only registry of the public names of records: six characters each, one record each, never reused.

One row per record: ``kind`` names the family (``task``, ``timeline`` or ``record``) and ``target`` the record's internal
id, so one internal id may be named once per family and one public id names one record of any family. A new Task whose key
is already a public id writes its row in the transaction that writes the Task; every other record is named by the startup
fill (``qorqut.storage.public_ids``), or, outside its list, by the first read that shows it, from the shared pool
(``qorqut_operations.records.public_ids``). ``id`` compares without case, so a note that quoted one in capitals resolves
too; five characters are still accepted, for a store that registered a record before this pool existed.

Rows are never edited or deleted: history that quotes an id keeps naming the record it named, and a reused id would name
two. Host bookkeeping: never exported to history.
"""
from __future__ import annotations

import json
import logging

from qorqut_operations.records import public_ids as records
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

logger = logging.getLogger(__name__)

OWNER = 'public-ids'
TABLE = 'public_ids'
TARGET_INDEX = 'public_ids_target'
IMMUTABLE_TRIGGER = 'public_ids_immutable'
RETAINED_TRIGGER = 'public_ids_retained'
SCHEMA = (
    '''CREATE TABLE public_ids (
    id TEXT PRIMARY KEY COLLATE NOCASE CHECK(length(id) BETWEEN 5 AND 6),
    kind TEXT NOT NULL CHECK(length(kind) BETWEEN 1 AND 40),
    target TEXT NOT NULL CHECK(length(target) BETWEEN 1 AND 300),
    created_at TEXT NOT NULL,
    UNIQUE(kind,target)
)''',
    f'CREATE INDEX {TARGET_INDEX} ON public_ids(target)',
    f'''CREATE TRIGGER {IMMUTABLE_TRIGGER} BEFORE UPDATE ON public_ids
BEGIN SELECT RAISE(ABORT,'A public id is never edited'); END''',
    f'''CREATE TRIGGER {RETAINED_TRIGGER} BEFORE DELETE ON public_ids
BEGIN SELECT RAISE(ABORT,'A public id is never deleted'); END''',
)


def storage_contribution() -> StorageContribution:
    return StorageContribution(OWNER, {TABLE: TableSpec(('id',), mutable=False, revision_column=None)}, schema=SCHEMA)


def names(source, pairs):
    """``{internal id: public id}`` for the ``(kind, internal id)`` pairs a host text or result is about to show.

    Registered ids are read, never drawn again. A record shown for the first time costs one short write: in ``source``'s
    own unit when that unit may write, and otherwise in one write unit of its own (which opens without the writer and takes
    it only for that insert). A pair nothing can name is left out, so a caller shows the internal id it has rather than
    losing the whole text: naming is presentation, never a reason to fail a read."""
    wanted, found = {}, {}
    for kind, identity in pairs:
        if identity and identity not in wanted:
            wanted[identity] = kind

    def read(connection, pairs):
        # ``records.registered`` for all of them in one query: the name of the asked kind, else the oldest that is not a receipt's.
        rows = connection.execute(
            'SELECT target, kind, id FROM public_ids WHERE target IN (SELECT value FROM json_each(?)) ORDER BY created_at, id',
            (json.dumps([identity for identity in pairs if isinstance(identity, str)]),)).fetchall()
        asked = {target: name for target, kind, name in rows if kind == pairs[target]}
        oldest = {target: name for target, kind, name in reversed(rows) if kind != 'receipt'}
        return {identity: asked.get(identity, oldest.get(identity)) for identity in pairs}

    def draw(connection, pairs):
        return {identity: records.public_for(connection, identity, kind) for identity, kind in pairs.items()}

    if hasattr(source, 'connection'):
        found = {identity: name for identity, name in read(source.connection, wanted).items() if name is not None}
        wanted = {identity: kind for identity, kind in wanted.items() if identity not in found}
        if not wanted:
            return found
        if getattr(source, 'writable', False):
            return {**found, **{identity: name for identity, name in draw(source.connection, wanted).items()
                                if name is not None}}
        if source.database is None:
            return found
        source = source.database
    try:
        drawn = source.write_if_needed(lambda uow: draw(uow.connection, wanted), operation='public_ids.names')
    except Exception:
        logger.exception("Public ids could not be named; the internal ids are shown instead")
        return found
    return {**found, **{identity: name for identity, name in drawn.items() if name is not None}}
