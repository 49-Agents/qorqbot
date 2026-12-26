from .assembly import StorageContribution

OWNER = "operations.list-indexes"
SCHEMA = (
    "CREATE INDEX jobs_project_created ON jobs(project_id, created_at, id)",
    "CREATE INDEX jobs_project_active ON jobs(project_id, created_at) WHERE state IN ('running','applying')",
    "CREATE INDEX jobs_project_queued ON jobs(project_id, kind) WHERE state='queued'",
    "CREATE INDEX routine_runs_namespace_created ON routine_runs(namespace, created_at, id)",
    "CREATE INDEX routine_runs_project_created ON routine_runs(project_id, created_at, id)",
)
OBJECTS = frozenset(("index", statement.split()[2]) for statement in SCHEMA)


def storage_contribution():
    return StorageContribution(OWNER, schema=SCHEMA, required_tables=frozenset({"jobs", "routine_runs"}))
