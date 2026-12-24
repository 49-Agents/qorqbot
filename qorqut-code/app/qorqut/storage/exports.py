"""Deterministic, explicitly selected operational projections, never authority."""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import sqlite3

from qorqut_operations.contracts import canonical_bytes, canonical_hash
from qorqut_operations.crm import TABLES as CRM_TABLES
from qorqut_operations.storage.files import RegisteredFileTarget
from qorqut_operations.projects.links import TABLES as PROJECT_LINK_TABLES
from qorqut_operations.storage.specs import CORE_TABLES
from qorqut.composition.schema import record_contributions
from qorqut.composition.tables import TABLE_SPECS
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.storage.safe_io import atomic_write
from qorqut.composition.locations import project_root

# Every table exists in a target store: the version-gated skips of the migrated v1 databases are gone.
# The engine's operational-record tables (Tasks, threads, tags, Actions, the Context queue) are specified by their owners.
TABLES = {**CORE_TABLES, **TABLE_SPECS, **PROJECT_LINK_TABLES,
          "crm_entries": CRM_TABLES["crm_entries"],
          **{name: spec for part in record_contributions() for name, spec in part.tables.items()}}
EXPORT_VERSION = 1
# ``crm_entries`` (a CRM Table's memberships and local cells) joins the table stores. ``crm_activity_events`` - recorded email
# and message observations - is deliberately absent from every broad export: external bodies stay in the database and in the
# separately protected history, never in these Git projections.
PROJECT_TABLES = ("relationships", "context_reviews", "context_review_states", "context_entities", "data_tables", "data_rows", "crm_entries", "table_versions", "project_configs", "tasks", "thread_messages", "item_tags",
    "documents", "action_logs", "action_revisions",
    "learning_candidates", "learning_decisions", "learning_history", "learning_runs",
    "routines", "routine_runs",
    # Project records: the explicit cross-scope associations of one Project (never private conversation content).
    "project_item_links")
GLOBAL_TABLES = ("tasks", "thread_messages", "item_tags", "relationships", "project_configs", "agent_profiles", "documents", "routines", "routine_runs",
                 "learning_candidates", "learning_decisions", "learning_history", "learning_runs",
                 # Global-stored actions and every action's project memberships (the action scope).
                 "action_logs", "action_revisions", "action_projects", "tags",
                 # Global general tables share the project table stores under a NULL project.
                 "data_tables", "data_rows", "crm_entries", "table_versions")
PROJECTION_NOTICE = "Generated from SQLite. Read-only history/recovery projection; edits are not imported."


def snapshot_connection(path):
    connection = sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def export_rows(connection, table, project_id=...):
    if table not in (*PROJECT_TABLES, *GLOBAL_TABLES, "projects", "principals", "artifacts"):
        raise ValueError("Table is not in the operational export catalog")
    spec = TABLES[table]
    where, parameters = "", ()
    if project_id is not ...:
        if not spec.scope_column:
            raise ValueError("Export table is not project-scoped")
        where, parameters = f' WHERE "{spec.scope_column}" IS ?', (project_id,)
    if table == 'documents':
        where += (' AND ' if where else ' WHERE ') + "kind != 'working_memory'"
    order = ", ".join(f'"{key}"' for key in spec.keys)
    selected = "project_id,id,table_id,table_revision,sequence,actor_id,operation,path,snapshot_hash,git_commit,created_at" if table == "table_versions" else "*"
    records = [decode_row(row) for row in connection.execute(f'SELECT {selected} FROM "{table}"{where} ORDER BY {order}', parameters)]
    if table == 'documents':
        for row in records:
            if isinstance(row.get('metadata_json'), dict):
                row['metadata_json'].pop('working_memory_id', None)
    return records


@dataclass(frozen=True)
class ExportBundle:
    files: dict[str, bytes]
    counts: dict[str, int]
    fingerprint: str


def build_exports(snapshot, paths):
    """Build from one immutable SQLite snapshot; no live multi-transaction reads."""
    root, files, counts = paths.operations, {}, {}

    def add(directory, table, rows, scope):
        filename = f"{directory}/{table}.json"
        data = {"schema_version": EXPORT_VERSION, "generated": True, "authority": "sqlite",
                "notice": PROJECTION_NOTICE, "scope": scope, "table": table, "records": rows}
        files[filename] = canonical_bytes(data) + b"\n"
        counts[filename] = len(rows)

    connection = snapshot_connection(snapshot)
    try:
        projects = export_rows(connection, "projects")
        add("exports", "projects", projects, "global")
        public_principals = [{key: row[key] for key in ("id", "kind", "display_name", "active", "revision")}
                             for row in export_rows(connection, "principals")]
        add("exports", "principals", public_principals, "global")
        add("exports", "artifacts", export_rows(connection, "artifacts"), "global")
        for table in GLOBAL_TABLES:
            add("exports", table, export_rows(connection, table, None if TABLES[table].scope_column else ...), "global")
        for project in projects:
            directory = project_root(paths, project).relative_to(root).as_posix() + "/exports"
            add(directory, "projects", [project], project["id"])
            for table in PROJECT_TABLES:
                add(directory, table, export_rows(connection, table, project["id"]), project["id"])
    finally:
        connection.close()
    hashes = {name: hashlib.sha256(body).hexdigest() for name, body in sorted(files.items())}
    fingerprint = canonical_hash(hashes)
    # Manifest keys use the same slash-separated bundle paths as the projections on every host.
    directories = {Path(name).parent.as_posix() for name in files}
    for directory in sorted(directories):
        owned = {name.rsplit("/", 1)[1]: count for name, count in counts.items()
                 if Path(name).parent.as_posix() == directory}
        files[directory + "/manifest.json"] = canonical_bytes({"schema_version": EXPORT_VERSION, "generated": True,
            "authority": "sqlite", "notice": PROJECTION_NOTICE, "record_counts": owned,
            "content_hashes": {name.rsplit("/", 1)[1]: hashes[name] for name in sorted(hashes)
                               if Path(name).parent.as_posix() == directory}}) + b"\n"
    return ExportBundle(files, counts, fingerprint)


def publish_exports(bundle, paths):
    """Replace only known projection filenames, publishing each scope manifest last."""
    changed = []
    for name in sorted(bundle.files, key=lambda name: (name.endswith("/manifest.json"), name)):
        path = RegisteredFileTarget(paths.operations, name).resolve()
        if atomic_write(path, bundle.files[name]):
            changed.append(name)
    return {"fingerprint": bundle.fingerprint, "record_counts": bundle.counts, "changed": changed}
