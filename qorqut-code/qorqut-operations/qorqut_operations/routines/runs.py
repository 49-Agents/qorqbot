from dataclasses import replace

from qorqut_operations.background.service import OPEN_STATES
from qorqut_operations.contracts import canonical_hash, new_id


def targets(row, allowed_project_ids, uow):
    """The projects that one firing of a routine runs in; None is Global."""
    if row["scope"] == "project":
        return [row["project_id"]]
    if row["target"] == "root":
        return [None]
    return [project for project, in uow.connection.execute("SELECT id FROM projects ORDER BY id") if project in allowed_project_ids]


def active_job(uow, routine_id, project_id=False):
    """Whether a run of the routine is unfinished: anywhere, or in ``project_id``, where None is Global."""
    condition, values = ("", ()) if project_id is False else ("AND project_id IS ? ", (project_id,))
    return uow.connection.execute(
        f"SELECT 1 FROM jobs WHERE json_extract(definition_ref_json,'$.routine_id')=? {condition}AND {OPEN_STATES} LIMIT 1",
        (routine_id, *values)).fetchone() is not None


def add_run(programs, builder, row, project_id, uow, *, trigger="manual", slot=None, missed=0, group_id=None):
    """Plans one run of a routine and returns its job and run ids. ``row`` is the ``routines`` row with the ``revision`` and
    ``timezone`` of its schedule."""
    run_id, job_id, revision = new_id(), new_id(), row["revision"]
    group = {"run_group_id": group_id or canonical_hash([row["namespace"], row["id"], trigger, slot or run_id]), "missed": missed}
    values = programs.job_values(
        replace(builder.ctx, project_id=project_id), row["job_kind"], row["arguments_json"], uow, job_id=job_id, definition_extra={
            "routine_run_id": run_id, "routine_id": row["id"], "routine_revision": revision, "trigger": trigger,
            "run_timeout_seconds": row["timeout_seconds"], "scope": row["scope"], **group})
    definition = {"name": row["name"], "program": row["job_kind"], "arguments": row["arguments_json"], "revision": revision,
                  "timezone": row["timezone"]}
    builder.record("routine_runs", run_id, None, {
        "id": run_id, "namespace": row["namespace"], "routine_id": row["id"], "project_id": project_id, "trigger": trigger,
        "slot": slot, "state": "queued", "started_at": builder.at,
        "result_json": {"job_id": job_id, **group, "definition": definition}}, project_id=project_id)
    builder.record("jobs", job_id, None, values, project_id=project_id)
    return job_id, run_id
