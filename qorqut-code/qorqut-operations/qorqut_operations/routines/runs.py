"""Where a routine runs and how one of its runs is queued: shared by the schedule engine's script handler and a manual run.

A routine row here is the joined definition (the ``routines`` row plus the schedule's ``revision`` and ``timezone``); it is plain
data, so this module needs nothing of the schedule tables."""

from dataclasses import replace

from qorqut_operations.contracts import canonical_hash, new_id

ACTIVE_JOB_STATES = ("queued", "running", "applying", "waiting_signoff", "cancel_requested")


def targets(row, allowed_project_ids, uow):
    """The projects (``None`` is Global) one firing of ``row`` runs in. A saved target keeps its meaning: an each-project routine
    never also runs in Global, and a root one never fans out."""
    if row["scope"] == "project":
        return [row["project_id"]]
    if row["target"] == "root":
        return [None]
    return [x[0] for x in uow.connection.execute("SELECT id FROM projects ORDER BY id") if x[0] in allowed_project_ids]


def active_job(uow, routine_id, project_id=False):
    """Whether a job of the routine is queued or running (in ``project_id`` when given; ``None`` is Global)."""
    marks = ",".join("?" for _ in ACTIVE_JOB_STATES)
    if project_id is False:
        return uow.connection.execute(
            f"SELECT 1 FROM jobs WHERE json_extract(definition_ref_json,'$.routine_id')=? AND state IN ({marks}) LIMIT 1",
            (routine_id, *ACTIVE_JOB_STATES)).fetchone() is not None
    return uow.connection.execute(
        f"SELECT 1 FROM jobs WHERE json_extract(definition_ref_json,'$.routine_id')=? AND project_id IS ? AND state IN ({marks}) LIMIT 1",
        (routine_id, project_id, *ACTIVE_JOB_STATES)).fetchone() is not None


def add_run(programs, builder, row, project_id, uow, *, trigger="manual", slot=None, missed=0, group_id=None):
    """Queue one run of ``row`` in ``project_id`` on ``builder`` (a ``routine_runs`` row and its ``jobs`` row); ``(job_id, run_id)``."""
    run_id, job_id = new_id(), new_id()
    group_id = group_id or canonical_hash([row["namespace"], row["id"], trigger, slot or run_id])
    context = replace(builder.ctx, project_id=project_id)
    values = programs.job_values(context, row["job_kind"], row["arguments_json"], uow, job_id=job_id,
        definition_extra={"routine_run_id": run_id, "routine_id": row["id"], "routine_revision": row["revision"],
            "trigger": trigger, "run_timeout_seconds": row["timeout_seconds"], "scope": row["scope"],
            "run_group_id": group_id, "missed": missed})
    builder.record("routine_runs", run_id, None, {"id": run_id, "namespace": row["namespace"], "routine_id": row["id"],
        "project_id": project_id, "trigger": trigger, "slot": slot, "state": "queued", "started_at": builder.at,
        "result_json": {"job_id": job_id, "run_group_id": group_id, "missed": missed, "definition": {
            "name": row["name"], "program": row["job_kind"], "arguments": row["arguments_json"],
            "revision": row["revision"], "timezone": row["timezone"]}}}, project_id=project_id)
    builder.record("jobs", job_id, None, values, project_id=project_id)
    return job_id, run_id
