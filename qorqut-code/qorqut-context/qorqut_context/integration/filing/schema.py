from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from ..queue.schema import INPUTS, SCOPE, abort, json_column

SOURCE_KINDS = ("general", "action")
# Each filing source kind and the prefix of its controlled path, ``<prefix><source id>.txt``.
FILING_KINDS = {"document": "foundation/documents/", "instruction": "foundation/instructions/"}
PROGRAMS = ("context.file", "context.instruct")

# The statements below are stored schema text: every character, line breaks included, is fixed.
BINDINGS, VERSIONS, FILINGS, COMPLETIONS = ("context_source_bindings", "context_source_versions", "context_filings",
                                            "context_completions")
_ID = "id TEXT PRIMARY KEY CHECK (length(id) = 36)"
_SAME_SOURCE = "v.source_kind = NEW.source_kind AND v.source_id = NEW.source_id"


def _digest(name):
    return f"{name} TEXT NOT NULL CHECK (length({name}) = 64 AND {name} NOT GLOB '*[^0-9a-f]*')"


def _keep(table, updated, deleted):
    return (abort(f"{table}_immutable", f"UPDATE ON {table}", updated), abort(f"{table}_keep", f"DELETE ON {table}", deleted))


SCHEMA = (
    f"""CREATE TABLE {BINDINGS} (
    source_kind TEXT NOT NULL CHECK (source_kind IN ('general','action')),
    source_key TEXT NOT NULL CHECK (length(source_key) BETWEEN 1 AND 500),
    {SCOPE},
    bound_by_input TEXT NOT NULL REFERENCES {INPUTS}(id),
    bound_at TEXT NOT NULL,
    PRIMARY KEY (source_kind, source_key)
)""",
    f"CREATE INDEX context_source_bindings_by_scope ON {BINDINGS}(project_id, source_kind, source_key)",
    abort("context_source_bindings_admitting_input", f"""INSERT ON {BINDINGS}
WHEN NOT EXISTS (SELECT 1 FROM {INPUTS} i WHERE i.id = NEW.bound_by_input AND i.input_kind = NEW.source_kind
    AND i.project_id IS NEW.project_id)""", "A Context source binding records its admitting input''s kind and namespace"),
    *_keep(BINDINGS, "A Context source binding is immutable", "Context source bindings are retained"),
    f"""CREATE TABLE {VERSIONS} (
    {_ID},
    {SCOPE},
    source_kind TEXT NOT NULL CHECK (source_kind IN ('document','instruction')),
    source_id TEXT NOT NULL CHECK (length(source_id) = 36),
    source_revision INTEGER NOT NULL CHECK (source_revision >= 1),
    operation TEXT NOT NULL CHECK (operation IN ('add','edit','remove')),
    source_path TEXT NOT NULL CHECK (length(source_path) BETWEEN 1 AND 500),
    {_digest('source_digest')},
    retracts_revision INTEGER CHECK (retracts_revision IS NULL OR retracts_revision >= 1),
    created_by TEXT NOT NULL REFERENCES principals(id),
    created_at TEXT NOT NULL,
    UNIQUE (source_kind, source_id, source_revision),
    CHECK ((operation = 'remove') = (retracts_revision IS NOT NULL)),
    CHECK (retracts_revision IS NULL OR retracts_revision < source_revision),
    CHECK (source_path = CASE source_kind WHEN 'document' THEN 'foundation/documents/' ELSE 'foundation/instructions/' END
                         || source_id || '.txt')
)""",
    f"CREATE INDEX context_source_versions_by_scope ON {VERSIONS}(project_id, source_kind, source_id, source_revision)",
    abort("context_source_versions_lineage", f"""INSERT ON {VERSIONS}
WHEN NEW.source_revision IS NOT COALESCE((SELECT MAX(v.source_revision) FROM {VERSIONS} v
        WHERE {_SAME_SOURCE}), 0) + 1
  OR EXISTS (SELECT 1 FROM {VERSIONS} v WHERE {_SAME_SOURCE}
        AND v.project_id IS NOT NEW.project_id)
  OR NEW.operation IS NOT (CASE
        WHEN NEW.operation = 'remove' THEN 'remove'
        WHEN NOT EXISTS (SELECT 1 FROM {VERSIONS} v WHERE v.source_kind = NEW.source_kind
                 AND v.source_id = NEW.source_id) THEN 'add'
        WHEN (SELECT v.operation FROM {VERSIONS} v WHERE v.source_kind = NEW.source_kind
                 AND v.source_id = NEW.source_id ORDER BY v.source_revision DESC LIMIT 1) = 'remove' THEN 'add'
        ELSE 'edit' END)""", "A source version continues its accepted lineage in the same scope"),
    abort("context_source_versions_retraction", f"""INSERT ON {VERSIONS}
WHEN NEW.operation = 'remove' AND NOT EXISTS (
    SELECT 1 FROM {VERSIONS} v
    JOIN {FILINGS} f ON f.source_version_id = v.id
    JOIN {INPUTS} i ON i.id = f.input_id
    WHERE {_SAME_SOURCE} AND v.source_revision = NEW.retracts_revision
      AND v.operation != 'remove' AND i.state = 'published')""",
          "A retraction names one exact published version of its source"),
    *_keep(VERSIONS, "A source version is immutable", "Source versions are retained"),
    f"""CREATE TABLE {FILINGS} (
    {_ID},
    {SCOPE},
    source_version_id TEXT NOT NULL UNIQUE REFERENCES {VERSIONS}(id),
    request_id TEXT NOT NULL CHECK (length(request_id) BETWEEN 1 AND 200),
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id),
    program_id TEXT NOT NULL CHECK (program_id IN ('context.file','context.instruct')),
    program_version INTEGER NOT NULL CHECK (program_version >= 1),
    definition_digest TEXT NOT NULL CHECK (length(definition_digest) = 64),
    worker_id TEXT NOT NULL REFERENCES principals(id),
    initiated_by TEXT REFERENCES principals(id),
    input_id TEXT NOT NULL UNIQUE REFERENCES {INPUTS}(id) DEFERRABLE INITIALLY DEFERRED,
    created_at TEXT NOT NULL
)""",
    f"CREATE INDEX context_filings_by_scope ON {FILINGS}(project_id, created_at)",
    abort("context_filings_bound_job", f"""INSERT ON {FILINGS}
WHEN NOT EXISTS (SELECT 1 FROM jobs j WHERE j.id = NEW.job_id AND j.project_id IS NEW.project_id AND j.kind = NEW.program_id
        AND j.principal_id = NEW.worker_id AND j.initiated_by_principal_id IS NEW.initiated_by
        AND json_extract(j.arguments_json, '$.filing_id') = NEW.id AND j.state = 'queued')
  OR NOT EXISTS (SELECT 1 FROM {VERSIONS} v WHERE v.id = NEW.source_version_id AND v.project_id IS NEW.project_id
        AND ((v.source_kind = 'document' AND NEW.program_id = 'context.file')
          OR (v.source_kind = 'instruction' AND NEW.program_id = 'context.instruct' AND v.source_id = NEW.job_id)))""",
          "A filing binds its source version to its own prepared registered job"),
    *_keep(FILINGS, "A Context filing is immutable", "Context filings are retained"),
    abort("context_filing_controlled_inputs", f"""INSERT ON {INPUTS}
WHEN NEW.input_kind = 'general' AND (json_extract(NEW.payload_json, '$.path') LIKE 'foundation/documents/%'
        OR json_extract(NEW.payload_json, '$.path') LIKE 'foundation/instructions/%')
  AND NOT EXISTS (SELECT 1 FROM {FILINGS} f JOIN {VERSIONS} v ON v.id = f.source_version_id
        WHERE f.input_id = NEW.id AND f.project_id IS NEW.project_id AND v.source_path = json_extract(NEW.payload_json, '$.path')
          AND v.operation = NEW.operation)""", "Controlled Context paths hold only the input of their own filing"),
    f"""CREATE TABLE {COMPLETIONS} (
    {_ID},
    {SCOPE},
    filing_id TEXT NOT NULL UNIQUE REFERENCES {FILINGS}(id),
    job_id TEXT NOT NULL REFERENCES jobs(id),
    input_id TEXT NOT NULL UNIQUE REFERENCES {INPUTS}(id),
    source_version_id TEXT NOT NULL REFERENCES {VERSIONS}(id),
    outcome TEXT NOT NULL CHECK (outcome IN ('published','discarded')),
    context_event_id TEXT,
    published_commit TEXT,
    {json_column('reason_json')},
    {_digest('outcome_digest')},
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','applied','conflict')),
    {json_column('application_json')},
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    CHECK ((state = 'applied') = (resolved_at IS NOT NULL)),
    CHECK (state = 'pending' OR application_json IS NOT NULL),
    CHECK (outcome != 'published' OR (context_event_id IS NOT NULL AND published_commit IS NOT NULL)),
    CHECK (outcome != 'discarded' OR (reason_json IS NOT NULL AND published_commit IS NULL))
)""",
    f"CREATE INDEX context_completions_by_state ON {COMPLETIONS}(state, created_at)",
    abort("context_completions_bound", f"""INSERT ON {COMPLETIONS}
WHEN NOT EXISTS (SELECT 1 FROM {FILINGS} f JOIN {INPUTS} i ON i.id = f.input_id
        WHERE f.id = NEW.filing_id AND f.job_id = NEW.job_id AND f.input_id = NEW.input_id
          AND f.source_version_id = NEW.source_version_id AND f.project_id IS NEW.project_id
          AND i.state = NEW.outcome AND i.context_event_id IS NEW.context_event_id)""",
          "A completion binds its filing, job, input and source version to the input''s terminal outcome"),
    abort("context_completions_immutable", "UPDATE OF id, project_id, filing_id, job_id, input_id, source_version_id, "
          "outcome, context_event_id, published_commit,\n    reason_json, outcome_digest, created_at ON " + COMPLETIONS,
          "A completion''s outcome is immutable"),
    abort("context_completions_applied_final", f"UPDATE ON {COMPLETIONS}\nWHEN OLD.state = 'applied'",
          "An applied completion is final"),
    abort("context_completions_keep", f"DELETE ON {COMPLETIONS}", "Context completions are retained"))


def storage_contribution() -> StorageContribution:
    by_id = TableSpec(("id",), "project_id", False, None)
    return StorageContribution("context-filing", {
        BINDINGS: TableSpec(("source_kind", "source_key"), "project_id", False, None), VERSIONS: by_id, FILINGS: by_id,
        COMPLETIONS: TableSpec(("id",), "project_id", True, "revision")},
        {COMPLETIONS: frozenset({"project_id", "filing_id", "job_id", "input_id", "source_version_id", "outcome",
                                 "context_event_id", "published_commit", "reason_json", "outcome_digest", "created_at"})},
        SCHEMA, required_tables=frozenset({INPUTS}))
