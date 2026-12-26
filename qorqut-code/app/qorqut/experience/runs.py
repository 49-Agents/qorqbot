from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import partial
import logging
import os
import time
from zoneinfo import ZoneInfo

from qorqut_operations.background.schedule import RoutineError, parse_cron, prev_slot
from qorqut_operations.contracts import new_id
from qorqut_operations.storage.database import labelled

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.native_chat.fresh_runs import FreshRuns, RunSource, moment, stamp

from .schema import RUNS

LOG = logging.getLogger(__name__)

EXTRACTION, REVIEW = 'extraction', 'review'
ENVIRONMENT = {EXTRACTION: 'QORQUT_EXPERIENCE_EXTRACTION_AT', REVIEW: 'QORQUT_EXPERIENCE_REVIEW_AT'}
DEFAULTS = {EXTRACTION: '0 3 * * *', REVIEW: '0 6 * * 0'}
TITLES = {EXTRACTION: 'experience extraction', REVIEW: 'review and application'}
ZONE_ENVIRONMENT = ('QORQUT_EXPERIENCE_TIMEZONE', 'QORQUT_TIMEZONE', 'TZ')
FIRST_WINDOW = {EXTRACTION: timedelta(days=1), REVIEW: timedelta(days=7)}
LONGEST_WINDOW = timedelta(days=7)
# The first run of a kind is queued only this soon after its scheduled time.
FIRST_RUN_GRACE = timedelta(hours=1)
DUE_SECONDS = 60.0
TAG = 'qorqut-workflow'


def system_zone() -> str | None:
    try:
        with open('/etc/timezone', encoding='utf-8') as file:
            return file.readline().strip() or None
    except (OSError, UnicodeError):
        pass
    try:
        return os.path.realpath('/etc/localtime').partition('/zoneinfo/')[2] or None
    except OSError:
        return None


def zone_name(environ=None, system=system_zone) -> str:
    """The owner's setting outranks QORQUT_TIMEZONE, which is UTC wherever it was never set."""
    environ = os.environ if environ is None else environ
    from qorqut_operations import local_time
    own, *others = ((name, partial(environ.get, name)) for name in ZONE_ENVIRONMENT)
    for source, read in (own, ("the owner's Settings timezone", local_time.owner_timezone), *others, ('the system', system)):
        value = (read() or '').strip().lstrip(':')
        if not value:
            continue
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError):
            LOG.warning('%s names no known time zone (%r); looking further for the workflow schedule', source, value)
        else:
            return value
    return 'UTC'


def cron_from(environ, name, default, title, log) -> str | None:
    """None when switched off or mistyped: a typing mistake must not run a workflow at a time nobody chose."""
    value = (environ.get(name) or '').strip() or default
    if value.lower() in ('off', '0', 'false', 'no'):
        return None
    try:
        parse_cron(value)
    except RoutineError:
        log.warning('%s is not a five-field cron expression; the %s is not scheduled', name, title)
        return None
    return value


def schedules(environ=None) -> dict:
    environ = os.environ if environ is None else environ
    found = {kind: cron_from(environ, name, DEFAULTS[kind], TITLES[kind], LOG) for kind, name in ENVIRONMENT.items()}
    return {kind: cron for kind, cron in found.items() if cron}


def tagged(lines) -> str:
    """Chat never shows or indexes a tagged message as something the owner wrote."""
    return f'<{TAG}>\n' + '\n'.join(lines) + f'\n</{TAG}>'


def kickoff(run, zone=None, open_flares=0) -> str:
    zone or zone_name()     # resolving the zone logs what is wrong with its settings
    flares = [f'Open flares to review: {open_flares}.'] if run['kind'] == EXTRACTION else []
    return tagged([
        f'Scheduled workflow: {TITLES[run["kind"]]}.', f'Run: {run["id"]}', *flares,
        'This is a fresh conversation started for this run alone. Follow your instructions for this workflow from '
        'its first step: call experience_run_get, then do the work, then call experience_run_finish. Nobody is '
        'waiting for a reply in this chat.'])


def first_run(uow, table, where, params=(), order='slot'):
    found = uow.connection.execute(f'SELECT id FROM {table} WHERE {where} ORDER BY {order} LIMIT 1', params).fetchone()
    return uow.repository(table).get(found['id']) if found else None


def new_run(identity, slot, window_start, queued_at, **more) -> dict:
    empty = dict.fromkeys(('agent_id', 'conversation_id', 'started_at', 'seen_at', 'finished_at', 'result_json'))
    return {'id': identity, 'state': 'queued', 'slot': slot, 'window_start': window_start, 'window_end': slot,
            'attempts': 0, 'queued_at': queued_at, **empty, **more}


class RunQueue:
    def __init__(self, runtime, *, clock, monotonic, environ, zone):
        self.runtime = runtime
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic
        self._environ, self._zone = environ, zone
        self._due_at = float('-inf')

    @property
    def zone(self):
        # Not kept: the owner can change the timezone setting while the service runs.
        return self._zone if self._zone is not None else zone_name(self._environ)

    @property
    def database(self):
        return self.runtime.database

    def due(self, uow, *, force: bool = False) -> list[str]:
        """Ids of the runs changed; the caller owns the write transaction."""
        tick = self._monotonic()
        if not force and tick - self._due_at < DUE_SECONDS:
            return []
        # Not `finally`: a unit abandoned at its first write (not an Exception) is run again and must look again.
        try:
            changed = self._due(uow)
        except Exception:
            self._due_at = tick
            raise
        self._due_at = tick
        return changed

    def _due(self, uow) -> list[str]:
        raise NotImplementedError


class RowSource(RunSource):
    table = ''

    def __init__(self, runs):
        self.runs = runs

    @staticmethod
    def _row(found):
        return dict(found) if found else None

    def mark_opened(self, uow, run, conversation_id, now):
        return self._change(uow, run, {'conversation_id': conversation_id, 'seen_at': now})

    def mark_seen(self, uow, run, now):
        return self._change(uow, run, {'seen_at': now})

    def mark_waiting(self, uow, run, *, clear_seen=False):
        return self._change(uow, run, {'state': 'queued', 'conversation_id': None, **({'seen_at': None} if clear_seen else {})})

    def mark_abandoned(self, uow, run, reason, code, now):
        return self._change(uow, run, {'state': 'abandoned', 'finished_at': now,
                                       'result_json': {'reason': reason, **({'code': code} if code else {})}})

    def _change(self, uow, run, values) -> bool:
        repository = uow.repository(self.table)
        current = repository.get(run['id'])
        if current is None or current['state'] != 'running':
            return False
        repository.update(run['id'], values)
        return True


class RoleSource(RowSource):
    role = ''

    def _first(self, conn, where, order, *params):
        return self._row(conn.execute(f'SELECT * FROM {self.table} WHERE {where} ORDER BY {order} LIMIT 1', params).fetchone())

    def agents(self, conn) -> list[str]:
        found = [row[0] for row in conn.execute(
            f"SELECT DISTINCT agent_id FROM {self.table} WHERE state='running' AND agent_id IS NOT NULL ORDER BY agent_id")]
        if conn.execute(f"SELECT 1 FROM {self.table} WHERE state='queued' LIMIT 1").fetchone():
            holder = active_role_holder(conn, self.role)
            if holder and holder not in found:
                found.append(holder)
        return found

    def running(self, conn, agent_id):
        return self._first(conn, "state='running' AND agent_id=?", 'started_at, id', agent_id)

    def waiting(self, conn, agent_id):
        if active_role_holder(conn, self.role) != agent_id:
            return None
        return self._first(conn, "state='queued'", 'slot, queued_at, id')

    def mark_running(self, uow, run, agent_id, now):
        repository = uow.repository(self.table)
        current = repository.get(run['id'])
        if current is None or current['state'] != 'queued' or self.runs.running(uow) is not None:
            return None
        values = {'state': 'running', 'agent_id': agent_id, 'conversation_id': None, 'attempts': current['attempts'] + 1,
                  'started_at': now, 'seen_at': now, 'window_start': self.window_start(uow, current)}
        repository.update(run['id'], values)
        return {**current, **values}

    def window_start(self, uow, run) -> str:
        raise NotImplementedError


class Runs(RunQueue):
    def __init__(self, runtime, *, clock=None, monotonic=time.monotonic, spawn=None, environ=None, zone=None):
        super().__init__(runtime, clock=clock, monotonic=monotonic, environ=environ, zone=zone)
        self.driver = FreshRuns(runtime, clock=self._clock, monotonic=monotonic, spawn=spawn)
        self.driver.register(ExperienceSource(self))

    def schedules(self) -> dict:
        return schedules(self._environ)

    @staticmethod
    def running(uow):
        return first_run(uow, RUNS, "state='running'", order='started_at, id')

    @staticmethod
    def last_done_end(uow, kind):
        found = uow.connection.execute(f"SELECT max(window_end) FROM {RUNS} WHERE kind=? AND state='done'", (kind,)).fetchone()
        return found[0] if found else None

    def window_start(self, uow, kind, end: str, current: str | None = None) -> str:
        latest = moment(end)
        done = self.last_done_end(uow, kind)
        if done:
            begin = moment(done)
        else:
            begin = latest - FIRST_WINDOW[kind]
            if current:
                begin = min(begin, moment(current))
        return stamp(min(max(begin, latest - LONGEST_WINDOW), latest - timedelta(minutes=1)))

    def _due(self, uow) -> list[str]:
        found = self.schedules()
        if not found or active_role_holder(uow.connection, LEARNING_APPLIER_ROLE) is None:
            return []
        now, changed, runs = self._clock(), [], uow.repository(RUNS)
        for kind, cron in found.items():
            slot = prev_slot(cron, now, self.zone)
            text = stamp(slot)
            newest = uow.connection.execute(f'SELECT max(slot) FROM {RUNS} WHERE kind=?', (kind,)).fetchone()[0]
            if now - slot > FIRST_RUN_GRACE if newest is None else newest >= text:
                continue
            waiting = first_run(uow, RUNS, "kind=? AND state='queued'", (kind,))
            if waiting:
                identity = waiting['id']
                runs.update(identity, {'slot': text, 'window_end': text,
                                       'window_start': self.window_start(uow, kind, text, waiting['window_start'])})
            else:
                identity = new_id()
                skipped = kind == EXTRACTION and not uow.connection.execute(
                    "SELECT 1 FROM flares WHERE state='open' LIMIT 1").fetchone()
                done = {'state': 'done', 'finished_at': stamp(now), 'result_json': {'skipped': 'no open flares'}}
                runs.insert(new_run(identity, text, self.window_start(uow, kind, text), stamp(now), kind=kind,
                                    **(done if skipped else {})))
            changed.append(identity)
        return changed

    def step(self) -> None:
        self.driver.step()


class ExperienceSource(RoleSource):
    name = 'experience'
    label = 'Experience run'
    operation = 'experience.run'
    table = RUNS
    role = LEARNING_APPLIER_ROLE

    def window_start(self, uow, run):
        return self.runs.window_start(uow, run['kind'], run['window_end'], run['window_start'])

    def kickoff(self, run):
        with labelled(self.runs.database, 'experience.runs.kickoff'), self.runs.database.read() as uow:
            count = uow.connection.execute("SELECT count(*) FROM flares WHERE state='open'").fetchone()[0]
        return kickoff(run, self.runs.zone, count)

    def key(self, run):
        return f'experience:{run["id"]}:{run["attempts"]}'
