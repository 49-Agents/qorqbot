from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = "record-moves"
TABLE_MOVES = "table_moves"
DOCUMENT_MOVES = "document_moves"


def _schema(record, columns="", paths=""):
    moves = f"{record}_moves"
    return (
        f"""CREATE TABLE {moves} (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    move_id TEXT NOT NULL CHECK(length(move_id)=36),
    {record}_id TEXT NOT NULL,{columns}
    source_project_id TEXT NOT NULL REFERENCES projects(id),
    destination_project_id TEXT NOT NULL REFERENCES projects(id),{paths}
    revision_before INTEGER NOT NULL CHECK(revision_before >= 1),
    actor_id TEXT NOT NULL REFERENCES principals(id),
    moved_at TEXT NOT NULL,
    UNIQUE(move_id,{record}_id),
    CHECK(source_project_id IS NOT destination_project_id)
)""",
        f"CREATE INDEX {moves}_{record} ON {moves}({record}_id,seq)",
        f"""CREATE TRIGGER {moves}_immutable_update BEFORE UPDATE ON {moves}
BEGIN SELECT RAISE(ABORT,'A recorded {record} move is immutable'); END""",
        f"""CREATE TRIGGER {moves}_keep BEFORE DELETE ON {moves}
BEGIN SELECT RAISE(ABORT,'A recorded {record} move is retained'); END""")


SCHEMA = _schema("table") + _schema("document", "\n    kind TEXT NOT NULL,",
                                    "\n    source_path TEXT NOT NULL,\n    destination_path TEXT NOT NULL,")


def storage_contribution() -> StorageContribution:
    return StorageContribution(OWNER, dict.fromkeys((TABLE_MOVES, DOCUMENT_MOVES), TableSpec(("seq",), None, False, None)), schema=SCHEMA)


def moved_location(uow, kind, project_id, record_id):
    """The project to which a ``table`` or ``document`` moved from ``project_id``; None when it is still there or gone."""
    store = "data_tables" if kind == "table" else "documents"

    def held_in(scope):
        return uow.connection.execute(f"SELECT 1 FROM {store} WHERE project_id IS ? AND id=?", (scope, record_id)).fetchone()

    if held_in(project_id):
        return None
    record, place = "table" if kind == "table" else "document", project_id
    for source, destination in uow.connection.execute(f"SELECT source_project_id, destination_project_id FROM {record}_moves "
                                                      f"WHERE {record}_id=? ORDER BY seq LIMIT 1001", (record_id,)):
        if source == place:
            place = destination
    return place if place != project_id and held_in(place) else None
