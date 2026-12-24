"""The queue of workflow runs: what makes a run due, what starts it, and what is settled with the engine afterwards.

A workflow run is made by a request (``operations.py``) or by a schedule. Two passes serve the queue, and each does only what
its place allows:

``WorkflowRuns.due`` runs on the host's inbox reconcile pass, inside its write unit, so it reaches nothing outside the
database. For each active schedule it takes the latest time at or before now in the schedule's zone: the first time a schedule
is looked at the time is only recorded, unless it is less than an hour old, and later a time newer than the last one looked at
queues one run (only the latest missed time is caught up) unless a run of the schedule is still queued or running. It pauses
a schedule whose agent can no longer be given a run. It also gives the oldest queued run in an agent's current conversation
to the agent, when the agent has no running workflow run: the run is running and the agent gets one inbox event.

``WorkflowRuns.step`` runs on the native Chat backend's pass, outside any unit of work, paced to ``STEP_SECONDS``, and never
raises. It makes the calls to the workflow engine that the other pass cannot: it starts the engine run of a queued run that has
none (a run a schedule made) and begins its first step (``steps.py``), and cancels the engine run of every abandoned or cancelled
run, once. A schedule whose workflow the engine now refuses (gone, invalid, an argument missing or wrong) gets its run abandoned,
itself paused with the reason, and the coordinator told. A run that has no engine run is not started: the fresh-conversation
source and the promotion skip it.

A run in a fresh conversation is started and watched by the fresh-conversation driver (``native_chat/fresh_runs.py``), which
asks ``WorkflowSource`` about it; the driver is the one the experience runs use, so an agent has at most one running run across
both. A run in the agent's current conversation is never the driver's: it has no conversation of its own.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import time

from qorqut_operations.background.schedule import RoutineError, prev_slot
from qorqut_operations.contracts import DomainError, new_id

from qorqut.experience.runs import TAG, zone_name
from qorqut.managed_runtime.clients import TAKE_UP_WORK
from qorqut.native_chat.fresh_runs import FreshRuns, RunSource, stamp
from qorqut.native_chat.nudges import isolated
from qorqut_operations.storage.database import labelled

from . import access, inbox
from .engine import Engine, needs
from .schema import RUNS, SCHEDULES
from .steps import HOST

LOG = logging.getLogger(__name__)

DUE_SECONDS = 60.0                        # how often the reconcile pass looks at the schedules and the waiting current runs
STEP_SECONDS = 20.0                       # how often the outside pass looks at the engine runs
FIRST_SLOT_GRACE = timedelta(hours=1)     # a schedule looked at for the first time runs only a time this recent
ENGINE_BATCH = 5                          # engine runs one pass starts or settles
REQUESTED_BY = {'owner': 'the owner', 'coordinator': 'Ordubashy', 'schedule': 'a schedule'}
STARTED_BEFORE = 'This run was started before and its conversation was lost; continue from the step workflow_run_get shows.'


def kickoff(run: dict, add: str | None = None) -> str:
    """The first message of the fresh conversation of a run. It starts with a tag, so Chat never shows or indexes it as
    something the owner wrote. ``add`` is the text the workflow adds to its run's first message."""
    lines = [f'Workflow run: {" ".join((run["description"] or run["workflow_ref"]).split())}', f'Run: {run["id"]}',
             f'Workflow: {run["workflow_ref"]}', f'Requested by: {REQUESTED_BY[run["requested_kind"]]}']
    if add:
        lines.append(add)
    lines.append('This is a fresh conversation started for this run alone. Call workflow_run_get to read the run and its first '
                 'step. Work the steps in order and mark each with workflow_step_done. When every step is finished, call '
                 'workflow_run_finish with a summary and the output. Nobody is waiting for a reply in this chat.')
    if run['attempts'] > 1:
        lines.append(STARTED_BEFORE)
    return f'<{TAG}>\n' + '\n'.join(lines) + f'\n</{TAG}>'


def task_in_progress(conn, agent_id) -> bool:
    """Whether a Task with status ``working`` names the agent among its recorded workers: nothing
    open means no Task in progress. The Learning Applier holds no Tasks, so it never has one."""
    return conn.execute("SELECT 1 FROM tasks WHERE status='working' AND EXISTS "
                        "(SELECT 1 FROM json_each(tasks.worker_ids_json) WHERE value=?) LIMIT 1", (agent_id,)).fetchone() is not None


def running_run(conn, agent_id) -> dict | None:
    """The agent's running workflow run of either session, or None."""
    found = conn.execute(f"SELECT * FROM {RUNS} WHERE state='running' AND agent_id=? ORDER BY started_at, id LIMIT 1",
                         (agent_id,)).fetchone()
    return dict(found) if found else None


class WorkflowRuns:
    def __init__(self, runtime, *, clock=None, monotonic=time.monotonic, driver=None, spawn=None, environ=None, zone=None,
                 engine=None):
        self.runtime = runtime
        # The steps of a run (``steps.py``), set by the operations that own them: a scheduled run's first step is begun when its
        # engine run is started. Without them nothing is begun.
        self.steps = None
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic
        self._environ, self._zone = environ, zone
        self.engine = engine or Engine(runtime)
        self._due_at = self._step_at = float('-inf')
        if driver is None:
            driver = getattr(getattr(getattr(runtime, 'experience', None), 'runs', None), 'driver', None)
        # The driver the experience runs use is stepped by them. One made here is this class's to step.
        self._owns_driver = driver is None
        self.driver = driver or FreshRuns(runtime, clock=self._clock, monotonic=monotonic, spawn=spawn)
        self.driver.register(WorkflowSource(self))

    @property
    def database(self):
        return self.runtime.database

    @property
    def zone(self):
        # Not kept: the owner can change the timezone setting while the service runs.
        return self._zone if self._zone is not None else zone_name(self._environ)

    def now(self) -> str:
        return stamp(self._clock())

    # ----- the reconcile pass: database work only ---------------------------------------------------------------------

    def due(self, uow, *, force: bool = False) -> list[str]:
        """Queue the runs that schedules make due and give waiting current runs to their agents. The caller owns the write
        transaction, and nothing here reaches outside the database. Returns the ids of the runs it queued or started. Paced
        like the experience runs: the time is kept once the look has finished or failed."""
        tick = self._monotonic()
        if not force and tick - self._due_at < DUE_SECONDS:
            return []
        try:
            changed = self._due(uow)
        except Exception:
            self._due_at = tick
            raise
        self._due_at = tick
        return changed

    def _due(self, uow) -> list[str]:
        now, changed = self._clock(), []
        for row in uow.connection.execute(f"SELECT id FROM {SCHEDULES} WHERE status='active' ORDER BY created_at, id").fetchall():
            # One schedule that cannot be looked at must not stop the others, nor the runs waiting to be given.
            isolated(uow, 'Workflow schedule', lambda identity=row['id']: changed.extend(self._schedule(uow, identity, now)),
                     savepoint='workflow_schedule')
        isolated(uow, 'Workflow runs given', lambda: changed.extend(self._promote(uow, now)), savepoint='workflow_promote')
        return changed

    def _schedule(self, uow, identity, now) -> list[str]:
        schedules = uow.repository(SCHEDULES)
        schedule = schedules.get(identity)
        refused = access.refusal(uow.connection, schedule['agent_id'])
        if refused:
            self.pause(uow, schedule, refused)
            return []
        try:
            slot = prev_slot(schedule['cron'], now, schedule['timezone'] or self.zone)
        except RoutineError as error:
            self.pause(uow, schedule, f'Its time cannot be read: {error}')
            return []
        text, last = stamp(slot), schedule['last_slot']
        if last is not None and text <= last:
            return []
        # The first time a schedule is looked at, only a time that has just passed runs; later, the latest missed time does.
        # A run of the schedule that is still queued or running holds the next one back.
        made = []
        if (last is not None or now - slot <= FIRST_SLOT_GRACE) and not uow.connection.execute(
                f"SELECT 1 FROM {RUNS} WHERE schedule_id=? AND state IN ('queued','running') LIMIT 1", (identity,)).fetchone():
            made.append(self._queue(uow, schedule, now))
        schedules.update(identity, {'last_slot': text})
        return made

    def _queue(self, uow, schedule, now) -> str:
        """A queued run for the schedule, with no engine run yet: starting it is the outside pass's (``step``). Its session is
        the workflow's own, which only the engine run says."""
        identity = new_id()
        uow.repository(RUNS).insert({
            'id': identity, 'workflow_ref': schedule['workflow_ref'], 'description': '', 'agent_id': schedule['agent_id'],
            'session': None, 'state': 'queued', 'requested_by': None, 'requested_kind': 'schedule', 'schedule_id': schedule['id'],
            'arguments_json': schedule['arguments_json'], 'engine_run_id': None, 'engine_settled_at': None,
            'conversation_id': None, 'attempts': 0, 'queued_at': stamp(now), 'started_at': None, 'seen_at': None,
            'finished_at': None, 'closed_at': None, 'result_json': None})
        return identity

    def pause(self, uow, schedule, reason: str) -> bool:
        """Pause an active schedule with the reason, and tell the coordinator once. False when it was paused already."""
        if schedule['status'] != 'active':
            return False
        uow.repository(SCHEDULES).update(schedule['id'], {'status': 'paused', 'paused_reason': reason, 'updated_at': self.now()})
        inbox.tell_coordinator(uow, inbox.SCHEDULE_PAUSED, schedule['id'],
                               f'The schedule {schedule["id"]} of {schedule["workflow_ref"]} was paused: {reason}')
        return True

    def _promote(self, uow, now) -> list[str]:
        """The oldest queued run in the agent's current conversation becomes running when the agent has no running workflow
        run, and the agent is told. A run with no engine run waits for one."""
        started, runs = [], uow.repository(RUNS)
        agents = [row[0] for row in uow.connection.execute(
            f"SELECT DISTINCT agent_id FROM {RUNS} WHERE state='queued' AND session='current' AND engine_run_id IS NOT NULL "
            'ORDER BY agent_id')]
        for agent_id in agents:
            if running_run(uow.connection, agent_id) is not None or access.refusal(uow.connection, agent_id):
                continue
            found = uow.connection.execute(
                f"SELECT id FROM {RUNS} WHERE state='queued' AND session='current' AND engine_run_id IS NOT NULL AND agent_id=? "
                'ORDER BY queued_at, rowid LIMIT 1', (agent_id,)).fetchone()
            run = runs.get(found['id'])
            if inbox.assigned(uow, run) is None:
                continue                              # the agent cannot be told now: the run waits
            runs.update(run['id'], {'state': 'running', 'attempts': run['attempts'] + 1, 'started_at': stamp(now)})
            started.append(run['id'])
        return started

    # ----- the outside pass: the engine ------------------------------------------------------------------------------

    def step(self) -> None:
        """One look at the engine runs of the queue, outside any unit of work. Never waits for the database's writer longer
        than one short transaction and never raises: it runs on the backend's pass."""
        tick = self._monotonic()
        if tick - self._step_at < STEP_SECONDS:
            return
        self._step_at = tick
        if self._owns_driver:
            self.driver.step()
        for work in (self._start_engine_runs, self._settle_engine_runs):
            try:
                work()
            except DomainError:
                LOG.debug('Workflow run step deferred', exc_info=True)    # writes are closed, or the workflow store is busy
            except Exception:  # noqa: BLE001 - nothing here may stop the backend's pass
                LOG.warning('Workflow run step failed', exc_info=True)

    def _start_engine_runs(self) -> None:
        with labelled(self.database, 'workflow_runs.runs.start_engine_runs'), self.database.read() as uow:
            waiting = [row[0] for row in uow.connection.execute(
                f"SELECT id FROM {RUNS} WHERE state='queued' AND engine_run_id IS NULL ORDER BY queued_at, rowid LIMIT ?",
                (ENGINE_BATCH,))]
        for identity in waiting:
            with labelled(self.database, 'workflow_runs.runs.start_engine_runs'), self.database.read() as uow:
                run = uow.repository(RUNS).get(identity)
            try:
                self._start_engine_run(run)
            except DomainError as error:
                if error.code == 'operation_unavailable':
                    continue                          # the workflow store is busy or closed: asked again on a later pass
                self._refuse(run, error)

    def _start_engine_run(self, run: dict) -> None:
        selection = self.engine.selection(run['agent_id'])
        definition = self.engine.definition(run['workflow_ref'], selection)
        view = self.engine.start(run['workflow_ref'], run['arguments_json'], selection, run['id'])
        if view['state'] == 'waiting_arguments':
            self.engine.cancel(view['run_id'])
            raise DomainError('validation_error', needs([{'name': request['name'], 'prompt': request['prompt']}
                                                         for request in view['argument_requests']
                                                         if request['step'] is None or request['acquisition'] == 'ask_before_start']))
        values = {'engine_run_id': view['run_id'], 'session': view['run']['session'],
                  'description': definition.get('description') or ''}
        # The first step's context and ``started`` hooks are run now, so they are there when the agent first reads the run.
        fired = self.steps.start({**run, **values}) if self.steps is not None else []
        with self.database.transaction(operation='workflow.run-engine') as uow:
            self.runtime.application.ensure_writes_open(uow)
            current = uow.repository(RUNS).get(run['id'])
            stale = current is None or current['state'] != 'queued' or current['engine_run_id'] is not None
            if not stale:
                uow.repository(RUNS).update(run['id'], values)
                if fired:
                    self.steps.tell(uow, HOST, uow.repository(RUNS).get(run['id']), fired)
        if stale:
            # The run was cancelled meanwhile: the engine run just started has no run to belong to.
            self.engine.cancel(view['run_id'])

    def _refuse(self, run: dict, error: DomainError) -> None:
        """The engine refused to start this run: it is abandoned with the reason; its schedule is paused with the same, and
        the coordinator told."""
        reason = error.message
        with self.database.transaction(operation='workflow.run-refused') as uow:
            self.runtime.application.ensure_writes_open(uow)
            current = uow.repository(RUNS).get(run['id'])
            if current is None or current['state'] != 'queued' or current['engine_run_id'] is not None:
                return
            now = self.now()
            uow.repository(RUNS).update(run['id'], {'state': 'abandoned', 'finished_at': now, 'engine_settled_at': now,
                                                    'result_json': {'reason': reason, 'code': error.code}})
            schedule = uow.repository(SCHEDULES).get(run['schedule_id']) if run['schedule_id'] else None
            if schedule is not None:
                self.pause(uow, schedule, reason)
        LOG.warning('Workflow run %s was abandoned: %s', run['id'], reason)

    def _settle_engine_runs(self) -> None:
        """Cancel the engine run of every abandoned or cancelled run that still has one, then record that it was dealt with."""
        with labelled(self.database, 'workflow_runs.runs.settle_engine_runs'), self.database.read() as uow:
            waiting = [(row['id'], row['engine_run_id']) for row in uow.connection.execute(
                f"SELECT id, engine_run_id FROM {RUNS} WHERE state IN ('abandoned','cancelled') AND engine_run_id IS NOT NULL "
                'AND engine_settled_at IS NULL ORDER BY finished_at, id LIMIT ?', (ENGINE_BATCH,))]
        for identity, engine_run_id in waiting:
            try:
                self.engine.cancel(engine_run_id)
            except DomainError:
                continue                              # the workflow store is busy: asked again on a later pass
            self.settle(identity)

    def settle(self, identity: str) -> None:
        """Record that nothing is left to do to the run's engine run."""
        with self.database.transaction(operation='workflow.run-settled') as uow:
            self.runtime.application.ensure_writes_open(uow)
            uow.connection.execute(f'UPDATE {RUNS} SET engine_settled_at=? WHERE id=? AND engine_settled_at IS NULL',
                                   (self.now(), identity))


class WorkflowSource(RunSource):
    """The runs of workflow runs that are worked in a fresh conversation, as the fresh-conversation driver sees them. A run in
    the agent's current conversation is not shown to it: it has no conversation of its own to start or to watch.

    A run is shown only once it has an engine run. A waiting run may start when the agent has no running workflow run of
    either session and no Task in progress. A finished run's conversation is replaced by a fresh one with the fixed line the
    managed runtime starts agents with, unless the agent has a Task in progress."""

    name = 'workflow'
    label = 'Workflow run'
    operation = 'workflow.run'

    def __init__(self, runs: WorkflowRuns):
        self.runs = runs

    @staticmethod
    def _row(found):
        return dict(found) if found else None

    def agents(self, conn) -> list[str]:
        return [row[0] for row in conn.execute(
            f"SELECT DISTINCT agent_id FROM {RUNS} WHERE session='fresh' AND ((state IN ('queued','running') "
            "AND engine_run_id IS NOT NULL) OR (state IN ('done','cancelled','abandoned') AND conversation_id IS NOT NULL "
            'AND closed_at IS NULL)) ORDER BY agent_id')]

    def running(self, conn, agent_id):
        return self._row(conn.execute(f"SELECT * FROM {RUNS} WHERE state='running' AND session='fresh' AND agent_id=? "
                                      'ORDER BY started_at, id LIMIT 1', (agent_id,)).fetchone())

    def waiting(self, conn, agent_id):
        return self._row(conn.execute(f"SELECT * FROM {RUNS} WHERE state='queued' AND session='fresh' AND engine_run_id IS NOT NULL "
                                      'AND agent_id=? ORDER BY queued_at, rowid LIMIT 1', (agent_id,)).fetchone())

    def may_start(self, conn, run, agent_id):
        return running_run(conn, agent_id) is None and not task_in_progress(conn, agent_id)

    def mark_running(self, uow, run, agent_id, now):
        current = uow.repository(RUNS).get(run['id'])
        if (current is None or current['state'] != 'queued' or current['session'] != 'fresh' or not current['engine_run_id']
                or not self.may_start(uow.connection, current, agent_id)):
            return None
        values = {'state': 'running', 'conversation_id': None, 'attempts': current['attempts'] + 1, 'started_at': now,
                  'seen_at': now}
        uow.repository(RUNS).update(run['id'], values)
        return {**current, **values}

    def mark_opened(self, uow, run, conversation_id, now):
        return self._change(uow, run, {'conversation_id': conversation_id, 'seen_at': now})

    def mark_seen(self, uow, run, now):
        return self._change(uow, run, {'seen_at': now})

    def mark_waiting(self, uow, run, *, clear_seen=False):
        return self._change(uow, run, {'state': 'queued', 'conversation_id': None, **({'seen_at': None} if clear_seen else {})})

    def mark_abandoned(self, uow, run, reason, code, now):
        # The engine run is cancelled by the outside pass, which finds this run abandoned with no engine settlement.
        return self._change(uow, run, {'state': 'abandoned', 'finished_at': now,
                                       'result_json': {'reason': reason, 'code': code or 'conversation_ended'}})

    def kickoff(self, run):
        view = self.runs.engine.view(run['engine_run_id'])
        if view is None:
            raise DomainError('not_found', 'The workflow engine does not know the run of this workflow run')
        return kickoff(run, view['run'].get('add'))

    def key(self, run):
        return f'workflow:{run["id"]}:{run["attempts"]}'

    def after_finish(self, conn, agent_id):
        if task_in_progress(conn, agent_id):
            return None                               # the agent holds work: its conversation is left alone
        found = conn.execute(
            f"SELECT * FROM {RUNS} WHERE agent_id=? AND session='fresh' AND state IN ('done','cancelled','abandoned') "
            'AND conversation_id IS NOT NULL AND closed_at IS NULL ORDER BY finished_at, id LIMIT 1', (agent_id,)).fetchone()
        if found is None:
            return None
        return {'run': dict(found), 'text': TAKE_UP_WORK, 'key': f'workflow-close:{found["id"]}'}

    def mark_after_finish(self, uow, run, now):
        current = uow.repository(RUNS).get(run['id'])
        if current is None or current['closed_at'] is not None:
            return False
        uow.repository(RUNS).update(run['id'], {'closed_at': now})
        return True

    @staticmethod
    def _change(uow, run, values) -> bool:
        """Change one run that is still running. False when it is not: the agent finished it meanwhile."""
        current = uow.repository(RUNS).get(run['id'])
        if current is None or current['state'] != 'running':
            return False
        uow.repository(RUNS).update(run['id'], values)
        return True


__all__ = ['WorkflowRuns', 'WorkflowSource', 'kickoff', 'running_run', 'task_in_progress']
