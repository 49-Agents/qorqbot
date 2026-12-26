"""Inbox events of workflow runs: each is required for the agents it is about and seen only by them. The source id is the
run's id, or the schedule's."""
from __future__ import annotations

from qorqut_operations.discussion.events import SUMMARY_LIMIT, emit_event

from qorqut.management.identity import configured_ordubashy

SOURCE_TYPE = 'workflow_runs'
ASSIGNED, CANCELLED, FINISHED, SCHEDULE_PAUSED = ('workflow_run_assigned', 'workflow_run_cancelled', 'workflow_run_finished',
                                                  'schedule_paused')
WORKERS_RETIRED = 'workers_retired'     # the upgrade's notice that the permanent workers were retired
SCHEDULE_BLOCKED = 'schedule_blocked'     # a schedule skips its firings because its session is waiting (once per session)
STEP_EVENTS = ('workflow_step_started', 'workflow_step_done', 'workflow_step_submitted', 'workflow_step_approved',
               'workflow_step_returned', 'workflow_step_skipped', 'workflow_step_note')
# The acknowledgment of "waits for confirmation" events once the step is decided or skipped.
SETTLED = 'Settled: the step no longer waits for confirmation'


def clip(text, limit: int = SUMMARY_LIMIT) -> str:
    text = ' '.join(str(text or '').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def visible(ctx, row, uow) -> bool:
    if ctx.principal_kind != 'agent':
        return False
    return uow.connection.execute('SELECT 1 FROM inbox_deliveries WHERE event_id=? AND agent_id=? AND required=1',
                                  (row['id'], ctx.principal_id)).fetchone() is not None


def _emit(uow, source_id, event_type, summary, required, *, actor_id, visibility) -> int | None:
    return emit_event(uow, project_id=None, source_type=SOURCE_TYPE, source_id=source_id, source_revision=1, actor_id=actor_id,
                      event_type=event_type, summary=clip(summary), required=required, visibility=visibility)


def tell(uow, kind: str, source_id: str, summary: str, to, *, actor_id=None, visibility=None) -> int | None:
    if not to:
        return None
    return _emit(uow, source_id, kind, summary, [to], actor_id=actor_id, visibility=visibility)


def tell_coordinator(uow, kind: str, source_id: str, summary: str, *, actor_id=None) -> int | None:
    return tell(uow, kind, source_id, summary, configured_ordubashy(uow), actor_id=actor_id)


def assigned(uow, run: dict) -> int | None:
    what = clip(run['description'] or run['workflow_ref'], 300)
    return tell(uow, ASSIGNED, run['id'], f'Workflow run {run["id"]}: {what}. Call workflow_run_get to read the run and its '
                                          'first step.', run['agent_id'])


def step_kind(kind: str) -> str:
    return kind.replace('plan_step', 'workflow_step', 1)


def tell_step(uow, run_id: str, kinds, summary: str, recipients, marker, *, actor_id=None) -> int | None:
    names = [step_kind(kind) for kind in kinds]
    unknown = [name for name in names if name not in STEP_EVENTS]
    if unknown or not names:
        raise ValueError(f'Unknown workflow run step event: {unknown}')
    return _emit(uow, run_id, ','.join(names), summary, list(recipients), actor_id=actor_id,
                 visibility=dict(marker) if marker else None)


def step_announced(uow, run_id: str, notice: str) -> bool:
    return uow.connection.execute(
        "SELECT 1 FROM inbox_events WHERE source_type=? AND source_id=? AND json_extract(visibility_json,'$.plan_notice')=? LIMIT 1",
        (SOURCE_TYPE, run_id, notice)).fetchone() is not None


def settle_submissions(uow, run_id: str, operations=None, *, at: str) -> int:
    """Acknowledge the pending "waits for confirmation" deliveries, of the engine ``operations`` given, or all of the run's
    when None (the run ended); returns how many."""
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
