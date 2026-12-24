"""The one place that calls the script service (``qorqut.schedules.scripts``): plain functions run inside the caller's write unit.

Everything the ``schedules_*`` tools need of a script schedule's program, arguments, runs and cost goes through here, so a change
of the service's names or signatures is a change to this file alone. The service owns the ``routines`` row, the program checks and
the ``routine_runs``/``jobs`` rows; the tools own authority, cards and the ``schedules`` row's status."""

from __future__ import annotations

from qorqut_operations.contracts import DomainError


def _service(runtime):
    """The script service object: ``scripts.service_for(runtime)`` (set at ``register_operations`` as ``runtime.script_service``)."""
    from qorqut.schedules import scripts
    return scripts.service_for(runtime)


def check(runtime, uow, ctx, definition: dict, when: dict | None, previous_id: str | None = None) -> None:
    """Refuse a definition that create or edit would refuse (program, arguments, target, timeout), writing nothing."""
    _service(runtime).check(uow, ctx, definition, when, previous_id)


def create(runtime, uow, ctx, definition: dict, when: dict, now=None) -> str:
    return _service(runtime).create(uow, ctx, definition, when, now=now)


def edit(runtime, uow, ctx, routine_id: str, definition: dict, when: dict | None, expected_revision: int, now=None) -> None:
    _service(runtime).edit(uow, ctx, routine_id, definition, when, expected_revision, now=now)


def stop(runtime, uow, ctx, routine_id: str, job_id: str, target_project_id: str | None = None) -> dict:
    return _service(runtime).stop(uow, ctx, routine_id, job_id, target_project_id)


def costs(runtime, uow, ctx, args: dict) -> dict:
    return _service(runtime).costs(uow, ctx, args)


def manual_run(runtime, uow, ctx, routine_id: str) -> dict:
    return _service(runtime).manual_run(uow, ctx, routine_id)


def runs(runtime, uow, ctx, args: dict) -> dict:
    """``{items, next_cursor}`` of ``routine_runs`` (``args``: scope, routine_id, since, view recent|hourly, limit, cursor)."""
    return _service(runtime).runs(uow, ctx, args)


def program_view(runtime, uow, ctx, routine_id: str) -> dict:
    """The routine's program side: program, arguments, target, timeout_seconds, why, available, unavailable_reason."""
    try:
        return dict(_service(runtime).view(uow, ctx, routine_id))
    except DomainError as error:
        if error.code != "not_found":
            raise
        return {}


def routine_view(runtime, uow, ctx, schedule: dict) -> dict:
    """The old routine shape the dashboard and the record readers expect (program view over the schedule's own timing fields)."""
    view = program_view(runtime, uow, ctx, schedule["id"])
    when = schedule["when_json"] or {}
    metadata = view.get("metadata_json") or {}
    view.setdefault("program", view.get("job_kind"))
    view.setdefault("job_kind", view.get("program"))
    view.setdefault("why", metadata.get("why", ""))
    view.update(
        id=schedule["id"], name=schedule["name"], scope=schedule["scope"], project_id=schedule["project_id"],
        namespace=view.get("namespace") or ("global" if schedule["scope"] == "global" else schedule["project_id"]),
        schedule=when.get("cron"), timezone=when.get("timezone"), status=schedule["status"], revision=schedule["revision"],
        paused_reason=schedule["paused_reason"], next_at=schedule["next_at"], updated_at=schedule["updated_at"],
        created_at=view.get("created_at") or schedule["created_at"])
    return view
