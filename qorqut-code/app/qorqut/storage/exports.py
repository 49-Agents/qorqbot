from contextlib import closing
from dataclasses import dataclass
import hashlib
from pathlib import Path
import sqlite3

from qorqut.composition.locations import project_root
from qorqut.composition.schema import record_contributions
from qorqut.composition.tables import TABLE_SPECS
from qorqut_operations.contracts import canonical_bytes, canonical_hash
from qorqut_operations.crm import TABLES as CRM_TABLES
from qorqut_operations.projects.links import TABLES as PROJECT_LINK_TABLES
from qorqut_operations.storage.files import RegisteredFileTarget
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.storage.safe_io import atomic_write
from qorqut_operations.storage.specs import CORE_TABLES

TABLES = {**CORE_TABLES, **TABLE_SPECS, **PROJECT_LINK_TABLES, "crm_entries": CRM_TABLES["crm_entries"],
          **{name: spec for part in record_contributions() for name, spec in part.tables.items()}}
# ``crm_activity_events`` is in neither list on purpose: text of mails and messages from outside never reaches an export.
PROJECT_TABLES = tuple(
    "relationships context_reviews context_review_states context_entities data_tables data_rows crm_entries table_versions "
    "project_configs tasks thread_messages item_tags documents action_logs action_revisions learning_candidates "
    "learning_decisions learning_history learning_runs routines routine_runs project_item_links".split())
GLOBAL_TABLES = tuple(
    "tasks thread_messages item_tags relationships project_configs agent_profiles documents routines routine_runs "
    "learning_candidates learning_decisions learning_history learning_runs action_logs action_revisions action_projects tags "
    "data_tables data_rows crm_entries table_versions".split())
PROJECTION_NOTICE = "Generated from SQLite. Read-only history/recovery projection; edits are not imported."


def snapshot_connection(path):
    connection = sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def export_rows(connection, table, project_id=...):
    """``project_id=None`` is the global scope; without it the rows of every scope."""
    if table not in {*PROJECT_TABLES, *GLOBAL_TABLES, "projects", "principals", "artifacts"}:
        raise ValueError("Table is not in the operational export catalog")
    spec, conditions, parameters = TABLES[table], [], ()
    if project_id is not ...:
        if not spec.scope_column:
            raise ValueError("Export table is not project-scoped")
        conditions, parameters = [f'"{spec.scope_column}" IS ?'], (project_id,)
    columns = "*"
    if table == "documents":
        conditions.append("kind != 'working_memory'")
    elif table == "table_versions":
        columns = "project_id,id,table_id,table_revision,sequence,actor_id,operation,path,snapshot_hash,git_commit,created_at"
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    order = ", ".join(f'"{key}"' for key in spec.keys)
    rows = [decode_row(row) for row in connection.execute(f'SELECT {columns} FROM "{table}"{where} ORDER BY {order}', parameters)]
    for row in rows if table == "documents" else ():
        if isinstance(row.get("metadata_json"), dict):
            row["metadata_json"].pop("working_memory_id", None)
    return rows


@dataclass(frozen=True)
class ExportBundle:
    files: dict[str, bytes]
    counts: dict[str, int]
    fingerprint: str


def build_exports(snapshot, paths):
    files, counts = {}, {}
    head = {"schema_version": 1, "generated": True, "authority": "sqlite", "notice": PROJECTION_NOTICE}

    def add(folder, table, rows, scope="global"):
        name = f"{folder}/{table}.json"
        files[name] = canonical_bytes({**head, "scope": scope, "table": table, "records": rows}) + b"\n"
        counts[name] = len(rows)

    with closing(snapshot_connection(snapshot)) as connection:
        projects = export_rows(connection, "projects")
        add("exports", "projects", projects)
        add("exports", "principals", [{key: row[key] for key in ("id", "kind", "display_name", "active", "revision")}
                                      for row in export_rows(connection, "principals")])
        add("exports", "artifacts", export_rows(connection, "artifacts"))
        for table in GLOBAL_TABLES:
            add("exports", table, export_rows(connection, table, None if TABLES[table].scope_column else ...))
        for project in projects:
            folder = project_root(paths, project).relative_to(paths.operations).as_posix() + "/exports"
            add(folder, "projects", [project], project["id"])
            for table in PROJECT_TABLES:
                add(folder, table, export_rows(connection, table, project["id"]), project["id"])
    hashes = {name: hashlib.sha256(files[name]).hexdigest() for name in sorted(files)}
    for folder in sorted({name.rpartition("/")[0] for name in files}):
        own = {name.rpartition("/")[2]: name for name in hashes if name.rpartition("/")[0] == folder}
        files[folder + "/manifest.json"] = canonical_bytes({
            **head, "record_counts": {table: counts[name] for table, name in own.items()},
            "content_hashes": {table: hashes[name] for table, name in own.items()}}) + b"\n"
    return ExportBundle(files, counts, canonical_hash(hashes))


def publish_exports(bundle, paths):
    # The manifest of a folder comes last: until then the one that is there names the earlier files.
    names = sorted(bundle.files, key=lambda name: (name.endswith("/manifest.json"), name))
    return {"fingerprint": bundle.fingerprint, "record_counts": bundle.counts,
            "changed": [name for name in names
                        if atomic_write(RegisteredFileTarget(paths.operations, name).resolve(), bundle.files[name])]}
