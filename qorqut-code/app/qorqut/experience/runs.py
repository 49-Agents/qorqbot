"""The queue of the Learning Applier's workflow runs: what makes a run due, and what starts it.

Two workflows run on a schedule in the owner's time zone (``zone_name``): the experience extraction every day at 03:00 and
the review and application on Sunday at 06:00. Either time is changed, or the workflow switched off, with
``QORQUT_EXPERIENCE_EXTRACTION_AT`` and ``QORQUT_EXPERIENCE_REVIEW_AT`` (a five-field cron expression, or ``off``).

``Runs.due`` (the host's inbox reconcile pass, inside its write unit) queues a run when a scheduled time has passed. The
first run of a kind is queued only at its scheduled time, never for a time that passed before this store had the tables;
later, a time missed while the service was down is caught up. A run that is still waiting takes the newer time instead
of a second run being queued behind it.

``Runs.step`` (the native Chat backend's pass) hands the queue to the fresh-conversation driver
(``native_chat/fresh_runs.py``), which starts the oldest waiting run when no run is running and the agent is not in the
middle of a turn. Every run starts in a fresh conversation: the agent's idle conversation is closed and a new one is opened
whose first message names the run. One run at a time: a run that is due while another is running waits until that one is
finished. A run ends when the agent calls ``experience_run_finish``. One whose conversation ended without that is started
once more in another fresh conversation, then given up as ``abandoned``; an abandoned extraction loses nothing, because
the next extraction reads from the end of the last finished one. What is specific to the Learning Applier stays here: the
role, the two kinds, the schedule, the windows, the kickoff text and the ``experience_runs`` table, which ``ExperienceSource``
shows to the driver.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os
import time
from zoneinfo import ZoneInfo

from qorqut_operations.background.schedule import RoutineError, parse_cron, prev_slot
from qorqut_operations.contracts import new_id

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.native_chat.fresh_runs import FreshRuns, RunSource, moment, stamp
from qorqut_operations.storage.database import labelled

from .schema import RUNS

LOG = logging.getLogger(__name__)

EXTRACTION, REVIEW = 'extraction', 'review'
ENVIRONMENT = {EXTRACTION: 'QORQUT_EXPERIENCE_EXTRACTION_AT', REVIEW: 'QORQUT_EXPERIENCE_REVIEW_AT'}
DEFAULTS = {EXTRACTION: '0 3 * * *', REVIEW: '0 6 * * 0'}
TITLES = {EXTRACTION: 'experience extraction', REVIEW: 'review and application'}
ZONE_ENVIRONMENT = ('QORQUT_EXPERIENCE_TIMEZONE', 'QORQUT_TIMEZONE', 'TZ')
FIRST_WINDOW = {EXTRACTION: timedelta(days=1), REVIEW: timedelta(days=7)}
LONGEST_WINDOW = timedelta(days=7)
FIRST_RUN_GRACE = timedelta(hours=1)      # the first run of a kind is queued only this soon after its scheduled time
DUE_SECONDS = 60.0                        # how often the reconcile pass looks at the schedules
TAG = 'qorqut-workflow'


def system_zone() -> str | None:
    """The IANA name of this computer's own time zone, when the system says it."""
    try:
        with open('/etc/timezone', encoding='utf-8') as file:
            return file.readline().strip() or None
    except (OSError, UnicodeError):
        pass
    try:
        path = os.path.realpath('/etc/localtime')
    except OSError:
        return None
    return path.split('/zoneinfo/', 1)[1] if '/zoneinfo/' in path else None


def zone_name(environ=None, system=system_zone) -> str:
    """The time zone the two scheduled times are in: the owner's. The first of these that names a real zone:
    ``QORQUT_EXPERIENCE_TIMEZONE``, the owner's timezone setting, the installation's ``QORQUT_TIMEZONE``, this computer's own zone (``TZ``, then what the
    system says), and UTC when none does. The installation's zone alone would not do: it is UTC wherever it was never set,
    and 03:00 UTC is not the owner's night."""
    environ = os.environ if environ is None else environ
    from qorqut_operations import local_time
    sources = [('QORQUT_EXPERIENCE_TIMEZONE', environ.get), ("the owner's Settings timezone", lambda _: local_time.owner_timezone()),
               *((name, environ.get) for name in ZONE_ENVIRONMENT[1:]), ('the system', lambda _: system())]
    for source, read in sources:
        value = (read(source) or '').strip().lstrip(':')
        if not value:
            continue
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError):       # ``ZoneInfoNotFoundError`` is a ``KeyError``
            LOG.warning('%s names no known time zone (%r); looking further for the workflow schedule', source, value)
        else:
            return value
    return 'UTC'


def schedules(environ=None) -> dict:
    """``{kind: cron}`` of the workflows that are switched on. A value that is not a cron expression switches nothing on
    and is logged: a typing mistake must not run a workflow at a time nobody chose."""
    environ = os.environ if environ is None else environ
    found = {}
    for kind, name in ENVIRONMENT.items():
        value = (environ.get(name) or '').strip() or DEFAULTS[kind]
        if value.lower() in ('off', '0', 'false', 'no'):
            continue
        try:
            parse_cron(value)
        except RoutineError:
            LOG.warning('%s is not a five-field cron expression; the %s is not scheduled', name, TITLES[kind])
            continue
        found[kind] = value
    return found


def kickoff(run, zone=None, open_flares=0) -> str:
    """The first message of a run's fresh conversation. It starts with a tag, so Chat never shows or indexes it as something
    the owner wrote."""
    zone = zone or zone_name()
    lines = [f'Scheduled workflow: {TITLES[run["kind"]]}.', f'Run: {run["id"]}']
    if run['kind'] == EXTRACTION:
        lines.append(f'Open flares to review: {open_flares}.')
    lines.append('This is a fresh conversation started for this run alone. Follow your instructions for this workflow from '
                 'its first step: call experience_run_get, then do the work, then call experience_run_finish. Nobody is '
                 'waiting for a reply in this chat.')
    return f'<{TAG}>\n' + '\n'.join(lines) + f'\n</{TAG}>'


class RunQueue:
    """What the queues of runs share: the clock, the owner's time zone, and the pace of the look at what is due (``_due``)."""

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
        """Do what is due in the queue. The caller owns the write transaction. Returns the ids of the runs it changed. Paced
        like ``nudges.paced``: the time is kept once the look has finished or failed, so a unit that is abandoned at its
        first write and run again holding the writer looks again."""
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
        raise NotImplementedError


class RowSource(RunSource):
    """A source whose runs are the rows of one table (``table``)."""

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
        """Change one run that is still running. False when it is not: the agent finished it meanwhile."""
        current = uow.repository(self.table).get(run['id'])
        if current is None or current['state'] != 'running':
            return False
        uow.repository(self.table).update(run['id'], values)
        return True


class RoleSource(RowSource):
    """The runs of the holder of one role (``role``), the one agent that can have a waiting run."""

    role = ''

    def agents(self, conn) -> list[str]:
        found = [row[0] for row in conn.execute(
            f"SELECT DISTINCT agent_id FROM {self.table} WHERE state='running' AND agent_id IS NOT NULL ORDER BY agent_id")]
        if conn.execute(f"SELECT 1 FROM {self.table} WHERE state='queued' LIMIT 1").fetchone():
            holder = active_role_holder(conn, self.role)
            if holder and holder not in found:
                found.append(holder)
        return found

    def running(self, conn, agent_id):
        return self._row(conn.execute(
            f"SELECT * FROM {self.table} WHERE state='running' AND agent_id=? ORDER BY started_at, id LIMIT 1", (agent_id,)).fetchone())

    def waiting(self, conn, agent_id):
        if active_role_holder(conn, self.role) != agent_id:
            return None
        return self._row(conn.execute(
            f"SELECT * FROM {self.table} WHERE state='queued' ORDER BY slot, queued_at, id LIMIT 1").fetchone())

    def mark_running(self, uow, run, agent_id, now):
        current = uow.repository(self.table).get(run['id'])
        if current is None or current['state'] != 'queued' or self.runs.running(uow) is not None:
            return None
        values = {'state': 'running', 'agent_id': agent_id, 'conversation_id': None, 'attempts': current['attempts'] + 1,
                  'started_at': now, 'seen_at': now, 'window_start': self.window_start(uow, current)}
        uow.repository(self.table).update(run['id'], values)
        return {**current, **values}

    def window_start(self, uow, run) -> str:
        """Where a run that starts now reads from."""
        raise NotImplementedError


class Runs(RunQueue):
    def __init__(self, runtime, *, clock=None, monotonic=time.monotonic, spawn=None, environ=None, zone=None):
        super().__init__(runtime, clock=clock, monotonic=monotonic, environ=environ, zone=zone)
        # The starting and watching of the runs is the driver's; this class only shows it the table (``ExperienceSource``).
        self.driver = FreshRuns(runtime, clock=self._clock, monotonic=monotonic, spawn=spawn)
        self.driver.register(ExperienceSource(self))

    def schedules(self) -> dict:
        return schedules(self._environ)

    # ----- rows -------------------------------------------------------------------------------------------------------

    @staticmethod
    def running(uow):
        found = uow.connection.execute(f"SELECT id FROM {RUNS} WHERE state='running' ORDER BY started_at, id LIMIT 1").fetchone()
        return uow.repository(RUNS).get(found['id']) if found else None

    @staticmethod
    def last_done_end(uow, kind):
        found = uow.connection.execute(f"SELECT max(window_end) FROM {RUNS} WHERE kind=? AND state='done'", (kind,)).fetchone()
        return found[0] if found else None

    def window_start(self, uow, kind, end: str, current: str | None = None) -> str:
        """Where a run of this kind reads from: the end of the last finished one, at most a week back. When none has finished:
        a day back (a week for the review), or ``current``, the start a waiting run already has, when that is earlier, so
        a run that waited keeps the days it waited through."""
        latest = moment(end)
        done = self.last_done_end(uow, kind)
        if done:
            begin = moment(done)
        else:
            begin = latest - FIRST_WINDOW[kind]
            if current:
                begin = min(begin, moment(current))
        return stamp(min(max(begin, latest - LONGEST_WINDOW), latest - timedelta(minutes=1)))

    # ----- what is due ------------------------------------------------------------------------------------------------

    def _due(self, uow) -> list[str]:
        """Queue the runs whose scheduled time has passed, or move the waiting ones to the newer time. Nothing is queued while
        no Learning Applier is registered."""
        found = self.schedules()
        if not found or active_role_holder(uow.connection, LEARNING_APPLIER_ROLE) is None:
            return []
        now, changed, runs = self._clock(), [], uow.repository(RUNS)
        for kind, cron in found.items():
            slot = prev_slot(cron, now, self.zone)
            text = stamp(slot)
            newest = uow.connection.execute(f'SELECT max(slot) FROM {RUNS} WHERE kind=?', (kind,)).fetchone()[0]
            if newest is None and now - slot > FIRST_RUN_GRACE:
                continue
            if newest is not None and newest >= text:
                continue
            waiting = uow.connection.execute(f"SELECT id FROM {RUNS} WHERE kind=? AND state='queued' ORDER BY slot LIMIT 1",
                                             (kind,)).fetchone()
            if waiting:
                before = runs.get(waiting['id'])
                runs.update(waiting['id'], {'slot': text, 'window_end': text,
                                            'window_start': self.window_start(uow, kind, text, before['window_start'])})
                changed.append(waiting['id'])
                continue
            identity = new_id()
            skipped = kind == EXTRACTION and not uow.connection.execute("SELECT 1 FROM flares WHERE state='open' LIMIT 1").fetchone()
            runs.insert({'id': identity, 'kind': kind, 'state': 'done' if skipped else 'queued', 'slot': text,
                         'window_start': self.window_start(uow, kind, text), 'window_end': text, 'agent_id': None,
                         'conversation_id': None, 'attempts': 0, 'queued_at': stamp(now), 'started_at': None, 'seen_at': None,
                         'finished_at': stamp(now) if skipped else None,
                         'result_json': {'skipped': 'no open flares'} if skipped else None})
            changed.append(identity)
        return changed

    def step(self) -> None:
        """One look at the queue, by the fresh-conversation driver. Never waits and never raises: it runs on the backend's
        pass."""
        self.driver.step()


class ExperienceSource(RoleSource):
    """The Learning Applier's runs, as the fresh-conversation driver sees them. The one agent that can have a waiting run is
    the holder of the role; the states are the table's own, and so are the texts."""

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


__all__ = ['EXTRACTION', 'REVIEW', 'ExperienceSource', 'RoleSource', 'RowSource', 'RunQueue', 'Runs', 'TITLES', 'kickoff', 'moment', 'schedules', 'stamp', 'zone_name']
