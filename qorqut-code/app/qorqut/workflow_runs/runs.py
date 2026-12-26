"""The queue of workflow runs.

A run made by ``sessions_start`` or a session schedule belongs to its session and has no queue of its own. The queue,
the current conversation and the fresh-conversation driver are the Learning Applier's. ``due`` (database only, inside the
host's write unit) hands out current-conversation runs; ``step`` (outside any unit) makes the engine calls, and a run
without an engine run is neither promoted nor started.
"""
from __future__ import annotations

import logging
import time

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.database import labelled
from qorqut_operations.storage.repositories import decode_row

from qorqut.experience.runs import RowSource, RunQueue, tagged
from qorqut.managed_runtime.clients import TAKE_UP_WORK
from qorqut.native_chat.fresh_runs import FreshRuns, stamp
from qorqut.native_chat.nudges import isolated
from qorqut.schedules.schema import SCHEDULES

from . import access, inbox
from .engine import Engine, needs
from .schema import RUNS
from .steps import HOST

LOG = logging.getLogger(__name__)

STEP_SECONDS = 20.0                       # how often the outside pass looks at the engine runs
ENGINE_BATCH = 5                          # engine runs one pass starts or settles
REQUESTED_BY = {'owner': 'the owner', 'coordinator': 'Ordubashy', 'schedule': 'a schedule'}
STARTED_BEFORE = ('This run was started before and its conversation was lost; continue from the step workflow_run_get '
                  'shows.')


def heading(run: dict, add: str | None = None) -> list[str]:
    """The lines every kickoff of a run starts with; ``add`` is what the workflow adds to its first message."""
    what = ' '.join((run['description'] or run['workflow_ref']).split())
    lines = [f'Workflow run: {what}', f'Run: {run["id"]}', f'Workflow: {run["workflow_ref"]}',
             f'Requested by: {REQUESTED_BY[run["requested_kind"]]}']
    return [*lines, add] if add else lines


def kickoff(run: dict, add: str | None = None) -> str:
    lines = heading(run, add)
    lines.append('This is a fresh conversation started for this run alone. Call workflow_run_get to read the run and its '
                 'first step. Work the steps in order and mark each with workflow_step_done. When every step is finished, '
                 'call workflow_run_finish with a summary and the output. Nobody is waiting for a reply in this chat.')
    if run['attempts'] > 1:
        lines.append(STARTED_BEFORE)
    return tagged(lines)


def running_run(conn, agent_id) -> dict | None:
    found = conn.execute(f"SELECT * FROM {RUNS} WHERE state='running' AND agent_id=? ORDER BY started_at, id LIMIT 1",
                         (agent_id,)).fetchone()
    return dict(found) if found else None


def start_engine_run(engine, run: dict) -> dict:
    """Start (or find, by the run's id) the engine run of ``run`` and return the columns it decides. One that still
    waits for arguments is cancelled and refused."""
    selection = engine.selection(run['agent_id'])
    definition = engine.definition(run['workflow_ref'], selection)
    view = engine.start(run['workflow_ref'], run['arguments_json'], selection, run['id'])
    if view['state'] == 'waiting_arguments':
        engine.cancel(view['run_id'])
        wanted = [{'name': request['name'], 'prompt': request['prompt']} for request in view['argument_requests']
                  if request['step'] is None or request['acquisition'] == 'ask_before_start']
        raise DomainError('validation_error', needs(wanted))
    return {'engine_run_id': view['run_id'], 'session': view['run']['session'],
            'description': definition.get('description') or ''}


def _unstarted(run) -> bool:
    return run is not None and run['state'] == 'queued' and run['engine_run_id'] is None


class WorkflowRuns(RunQueue):
    def __init__(self, runtime, *, clock=None, monotonic=time.monotonic, driver=None, spawn=None, environ=None,
                 zone=None, engine=None):
        super().__init__(runtime, clock=clock, monotonic=monotonic, environ=environ, zone=zone)
        self.steps = None       # set by the operations; without them no first step is begun
        self.engine = engine or Engine(runtime)
        self._step_at = float('-inf')
        if driver is None:
            driver = getattr(getattr(getattr(runtime, 'experience', None), 'runs', None), 'driver', None)
        self._owns_driver = driver is None      # a shared driver is stepped by the experience runs
        self.driver = driver or FreshRuns(runtime, clock=self._clock, monotonic=monotonic, spawn=spawn)
        self.driver.register(WorkflowSource(self))

    def now(self) -> str:
        return stamp(self._clock())

    def _due(self, uow) -> list[str]:
        changed = []
        isolated(uow, 'Workflow runs given', lambda: changed.extend(self._promote(uow, self._clock())),
                 savepoint='workflow_promote')
        return changed

    def pause(self, uow, schedule, reason: str) -> bool:
        """Pause an active schedule and tell the coordinator; False when it was not active."""
        if schedule['status'] != 'active':
            return False
        paused = {'status': 'paused', 'paused_reason': reason, 'paused_by': None, 'next_at': None}
        uow.repository(SCHEDULES, project_id=schedule['project_id']).update(
            schedule['id'], paused, expected_revision=schedule['revision'])
        inbox.tell_coordinator(uow, inbox.SCHEDULE_PAUSED, schedule['id'],
                               f'The schedule {schedule["id"]} ({schedule["name"]}) was paused: {reason}')
        return True

    def _promote(self, uow, now) -> list[str]:
        """The oldest queued run in an agent's current conversation runs once the agent has no running workflow run."""
        conn, runs, started = uow.connection, uow.repository(RUNS), []
        ready = "state='queued' AND session='current' AND engine_run_id IS NOT NULL"
        agents = [row[0] for row in conn.execute(
            f'SELECT DISTINCT agent_id FROM {RUNS} WHERE {ready} AND agent_id NOT IN (SELECT id FROM sessions) '
            'ORDER BY agent_id')]
        for agent_id in agents:
            if running_run(conn, agent_id) is not None or access.refusal(conn, agent_id):
                continue
            oldest = conn.execute(f'SELECT id FROM {RUNS} WHERE {ready} AND agent_id=? ORDER BY queued_at, rowid LIMIT 1',
                                  (agent_id,)).fetchone()
            run = runs.get(oldest['id'])
            if inbox.assigned(uow, run) is not None:     # an agent that cannot be told now: the run waits
                runs.update(run['id'], {'state': 'running', 'attempts': run['attempts'] + 1, 'started_at': stamp(now)})
                started.append(run['id'])
        return started

    def step(self) -> None:
        """One paced look at the engine runs; never raises, since it runs on the backend's pass."""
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
                LOG.debug('Workflow run step deferred', exc_info=True)    # writes closed, or the store busy
            except Exception:  # noqa: BLE001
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
                if error.code != 'operation_unavailable':     # busy or closed: asked again on a later pass
                    self._refuse(run, error)

    def _start_engine_run(self, run: dict) -> None:
        values = start_engine_run(self.engine, run)
        fired = self.steps.start({**run, **values}) if self.steps is not None else []
        with self.database.transaction(operation='workflow.run-engine') as uow:
            self.runtime.application.ensure_writes_open(uow)
            runs = uow.repository(RUNS)
            wanted = _unstarted(runs.get(run['id']))
            if wanted:
                runs.update(run['id'], values)
                if fired:
                    self.steps.tell(uow, HOST, runs.get(run['id']), fired)
        if not wanted:      # cancelled meanwhile: the engine run just started belongs to nothing
            self.engine.cancel(values['engine_run_id'])

    def _refuse(self, run: dict, error: DomainError) -> None:
        reason = error.message
        with self.database.transaction(operation='workflow.run-refused') as uow:
            self.runtime.application.ensure_writes_open(uow)
            runs = uow.repository(RUNS)
            if not _unstarted(runs.get(run['id'])):
                return
            now = self.now()
            runs.update(run['id'], {'state': 'abandoned', 'finished_at': now, 'engine_settled_at': now,
                                    'result_json': {'reason': reason, 'code': error.code}})
            if run['schedule_id']:
                schedule = decode_row(uow.connection.execute(f'SELECT * FROM {SCHEDULES} WHERE id=?',
                                                             (run['schedule_id'],)).fetchone())
                if schedule is not None:
                    self.pause(uow, schedule, reason)
            if getattr(self.runtime, 'sessions', None) is not None:
                self.runtime.sessions.refuse_in_uow(uow, run['agent_id'], reason)
        LOG.warning('Workflow run %s was abandoned: %s', run['id'], reason)

    def _settle_engine_runs(self) -> None:
        with labelled(self.database, 'workflow_runs.runs.settle_engine_runs'), self.database.read() as uow:
            waiting = [(row['id'], row['engine_run_id']) for row in uow.connection.execute(
                f"SELECT id, engine_run_id FROM {RUNS} WHERE state IN ('abandoned','cancelled') "
                'AND engine_run_id IS NOT NULL AND engine_settled_at IS NULL ORDER BY finished_at, id LIMIT ?',
                (ENGINE_BATCH,))]
        for identity, engine_run_id in waiting:
            try:
                self.engine.cancel(engine_run_id)
            except DomainError:
                continue                              # asked again on a later pass
            self.settle(identity)

    def settle(self, identity: str) -> None:
        with self.database.transaction(operation='workflow.run-settled') as uow:
            self.runtime.application.ensure_writes_open(uow)
            uow.connection.execute(f'UPDATE {RUNS} SET engine_settled_at=? WHERE id=? AND engine_settled_at IS NULL',
                                   (self.now(), identity))


class WorkflowSource(RowSource):
    """The runs worked in a fresh conversation, as the fresh-conversation driver sees them: not those of sessions, and
    none before it has an engine run."""

    name = 'workflow'
    label = 'Workflow run'
    operation = 'workflow.run'
    table = RUNS

    def agents(self, conn) -> list[str]:
        return [row[0] for row in conn.execute(
            f"SELECT DISTINCT agent_id FROM {RUNS} WHERE session='fresh' AND ((state IN ('queued','running') "
            "AND engine_run_id IS NOT NULL) OR (state IN ('done','cancelled','abandoned') AND conversation_id IS NOT NULL "
            'AND closed_at IS NULL)) AND agent_id NOT IN (SELECT id FROM sessions) ORDER BY agent_id')]

    def _first(self, conn, where, order, agent_id):
        sql = f'SELECT * FROM {RUNS} WHERE {where} ORDER BY {order} LIMIT 1'
        return self._row(conn.execute(sql, (agent_id,)).fetchone())

    def running(self, conn, agent_id):
        return self._first(conn, "state='running' AND session='fresh' AND agent_id=?", 'started_at, id', agent_id)

    def waiting(self, conn, agent_id):
        return self._first(conn, "state='queued' AND session='fresh' AND engine_run_id IS NOT NULL AND agent_id=?",
                           'queued_at, rowid', agent_id)

    def may_start(self, conn, run, agent_id):
        return running_run(conn, agent_id) is None

    def mark_running(self, uow, run, agent_id, now):
        runs = uow.repository(RUNS)
        current = runs.get(run['id'])
        if (current is None or current['state'] != 'queued' or current['session'] != 'fresh'
                or not current['engine_run_id'] or not self.may_start(uow.connection, current, agent_id)):
            return None
        values = {'state': 'running', 'conversation_id': None, 'attempts': current['attempts'] + 1, 'started_at': now,
                  'seen_at': now}
        runs.update(run['id'], values)
        return {**current, **values}

    def mark_abandoned(self, uow, run, reason, code, now):
        # The outside pass finds it abandoned with no engine settlement and cancels the engine run.
        return super().mark_abandoned(uow, run, reason, code or 'conversation_ended', now)

    def kickoff(self, run):
        view = self.runs.engine.view(run['engine_run_id'])
        if view is None:
            raise DomainError('not_found', 'The workflow engine does not know the run of this workflow run')
        return kickoff(run, view['run'].get('add'))

    def key(self, run):
        return f'workflow:{run["id"]}:{run["attempts"]}'

    def after_finish(self, conn, agent_id):
        found = self._first(conn, "agent_id=? AND session='fresh' AND state IN ('done','cancelled','abandoned') "
                                  'AND conversation_id IS NOT NULL AND closed_at IS NULL', 'finished_at, id', agent_id)
        if found is None:
            return None
        return {'run': found, 'text': TAKE_UP_WORK, 'key': f'workflow-close:{found["id"]}'}

    def mark_after_finish(self, uow, run, now):
        runs = uow.repository(RUNS)
        current = runs.get(run['id'])
        if current is None or current['closed_at'] is not None:
            return False
        runs.update(run['id'], {'closed_at': now})
        return True
