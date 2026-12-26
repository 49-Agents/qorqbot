"""The inbox events of workflow runs, and who may see them.

Four events about a run or a schedule, all of the source ``workflow_runs`` (the run's id, or the schedule's, is the source id)
and all *required* for the one agent they are about: ``workflow_run_assigned`` to the agent a run in its current conversation
was given to, ``workflow_run_cancelled`` to the agent whose running run was cancelled, ``workflow_run_finished`` to the
coordinator when a run is finished, and ``schedule_paused`` to the coordinator when a schedule can make no more
runs.

And the events of working a run's steps, which the host's step runner writes (``agents/step_runner.py``), named like the plan
step events of a Task with a ``workflow_`` prefix: ``workflow_step_started``, ``_done``, ``_submitted``, ``_approved``,
``_returned``, ``_skipped`` and ``_note``. Each is required for the principals the runner names, and carries a marker in
its visibility (``plan_notice``, ``plan_operation``, ``plan_step``) so that a notice is told once. An event is seen only by
the agents it was required for.
"""
from __future__ import annotations

from qorqut_operations.discussion.events import SUMMARY_LIMIT, emit_event

from qorqut.management.identity import configured_ordubashy

SOURCE_TYPE = 'workflow_runs'
ASSIGNED, CANCELLED, FINISHED, SCHEDULE_PAUSED = ('workflow_run_assigned', 'workflow_run_cancelled', 'workflow_run_finished',
                                                  'schedule_paused')
WORKERS_RETIRED = 'workers_retired'     # the upgrade retired the permanent workers; its notice names the HANDOVER.md listing everything
SCHEDULE_BLOCKED = 'schedule_blocked'     # a schedule skips its firings because its session is waiting (once per session)
# The events of working a run's steps, named like the runner's step event kinds.
STEP_EVENTS = ('workflow_step_started', 'workflow_step_done', 'workflow_step_submitted', 'workflow_step_approved',
               'workflow_step_returned', 'workflow_step_skipped', 'workflow_step_note')
# What an event that said a step waits for confirmation is acknowledged with once the step is decided or skipped.
SETTLED = 'Settled: the step no longer waits for confirmation'


def clip(text, limit: int = SUMMARY_LIMIT) -> str:
    text = ' '.join(str(text or '').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def visible(ctx, row, uow) -> bool:
    """Whether ``ctx`` may see this event: it is an agent in person and the event was required for it."""
    if ctx.principal_kind != 'agent':
        return False
    return uow.connection.execute('SELECT 1 FROM inbox_deliveries WHERE event_id=? AND agent_id=? AND required=1',
                                  (row['id'], ctx.principal_id)).fetchone() is not None


def tell(uow, kind: str, source_id: str, summary: str, to, *, actor_id=None, visibility=None) -> int | None:
    """Write one event required for ``to`` (an agent id, or None for nobody), cut to the inbox's summary limit. The acting
    principal is never told. Returns the event id, or None when nobody is addressed."""
    if not to:
        return None
    return emit_event(uow, project_id=None, source_type=SOURCE_TYPE, source_id=source_id, source_revision=1, actor_id=actor_id,
                      event_type=kind, summary=clip(summary), required=[to], visibility=visibility)


def tell_coordinator(uow, kind: str, source_id: str, summary: str, *, actor_id=None) -> int | None:
    return tell(uow, kind, source_id, summary, configured_ordubashy(uow), actor_id=actor_id)


def assigned(uow, run: dict) -> int | None:
    what = clip(run['description'] or run['workflow_ref'], 300)
    return tell(uow, ASSIGNED, run['id'], f'Workflow run {run["id"]}: {what}. Call workflow_run_get to read the run and its '
                                          'first step.', run['agent_id'])


def step_kind(kind: str) -> str:
    """The name of a plan step event (``plan_step_done``) as a workflow run's step event (``workflow_step_done``)."""
    return kind.replace('plan_step', 'workflow_step', 1)


def tell_step(uow, run_id: str, kinds, summary: str, recipients, marker, *, actor_id=None) -> int | None:
    """Write the one event for what working a step did, to ``recipients`` only (agent ids). ``kinds`` are the names of the plan
    step events the step runner gives; the event carries them as workflow step events. ``marker`` is kept on the event."""
    names = [step_kind(kind) for kind in kinds]
    unknown = [name for name in names if name not in STEP_EVENTS]
    if unknown or not names:
        raise ValueError(f'Unknown workflow run step event: {unknown}')
    return emit_event(uow, project_id=None, source_type=SOURCE_TYPE, source_id=run_id, source_revision=1, actor_id=actor_id,
                      event_type=','.join(names), summary=clip(summary), required=list(recipients),
                      visibility=dict(marker) if marker else None)


def step_announced(uow, run_id: str, notice: str) -> bool:
    """Whether the step event marked ``plan_notice: notice`` was already written for this run."""
    return uow.connection.execute(
        "SELECT 1 FROM inbox_events WHERE source_type=? AND source_id=? AND json_extract(visibility_json,'$.plan_notice')=? LIMIT 1",
        (SOURCE_TYPE, run_id, notice)).fetchone() is not None



def settle_submissions(uow, run_id: str, operations=None, *, at: str) -> int:
    """Acknowledge the pending deliveries that say a step of this run waits for confirmation; returns how many. ``operations`` are
    the engine operations the steps were handed in with: only their events are settled. Left out, every such event of the run
    is: the run ended, so nothing of it waits any more."""
    chosen = None if operations is None else list(operations)
    if chosen is not None and not chosen:
        return 0
    narrow = "" if chosen is None else (" AND json_extract(e.visibility_json,'$.plan_operation') IN ("
                                        + ",".join("?" for _ in chosen) + ")")
    return uow.connection.execute(
        "UPDATE inbox_deliveries SET acknowledged_at=?,outcome=? WHERE acknowledged_at IS NULL AND event_id IN ("
        "SELECT e.id FROM inbox_events e WHERE e.source_type=? AND e.source_id=? "
        "AND e.event_type LIKE '%workflow_step_submitted%'" + narrow + ")",
        (at, SETTLED, SOURCE_TYPE, run_id, *(chosen or ()))).rowcount
