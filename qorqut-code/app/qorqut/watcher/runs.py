"""The queue of the Watcher's runs: what makes a run due, what starts it, and what its kickoff says.

One workflow runs on a schedule in the owner's time zone: the watch at ``0 */4 * * *``. The time is changed, or the
watch switched off, with ``QORQUT_WATCHER_AT`` (a five-field cron expression, or ``off``).

``Runs.due`` (the host's inbox reconcile pass, inside its write unit) queues a run when a slot has passed. Nothing is
queued while no active holder of the Watcher role exists. A run that is still waiting when the next slot comes takes the
newer slot instead of a second run being queued behind it, and starts over with both its conversations. Every run reads the
8 hours before its slot and nothing else: it does not depend on any earlier run.

``Runs.step`` (the native Chat backend's pass) hands the queue to its own fresh-conversation driver
(``native_chat/fresh_runs.py``), which starts the waiting run when no Watcher run is running and the agent is not in the
middle of a turn; it waits while the product the Watcher runs on is at its usage limit. Every run starts in a fresh
conversation whose first message names the run. A run ends when the Watcher calls ``watcher_report_send``; one whose
conversation ended without that, or stopped working (the driver's ``restarts_idle``), is started once more in another fresh
conversation, then given up as ``abandoned``. The conversation of a finished (``done``) run is closed once the Watcher is
idle in it, with nothing opened after it. The compaction controller leaves the Watcher alone: a running run whose
conversation reaches the context limit is started again in a fresh one by the driver, within the same two conversations.
The driver is the Watcher's own, so its runs neither wait for nor hold back the Learning Applier's.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os
import time

from qorqut_operations.application.plans import timestamp
from qorqut_operations.background.schedule import RoutineError, parse_cron, prev_slot
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.records import public_ids

from qorqut import account_state
from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import WATCHER_ROLE
from qorqut.experience.runs import zone_name as owner_zone
from qorqut.intake_contracts import WatcherOpening
from qorqut.management.identity import configured_ordubashy
from qorqut.native_chat import store as chat_store
from qorqut.native_chat.fresh_runs import FreshRuns, RunSource, moment, stamp

from .schema import ITEM_KINDS, RUNS

LOG = logging.getLogger(__name__)

ENVIRONMENT = 'QORQUT_WATCHER_AT'
DEFAULT = '0 */4 * * *'
TITLE = 'watch'
WINDOW = timedelta(hours=8)              # every run reads the 8 hours before its slot
DUE_SECONDS = 60.0                        # how often the reconcile pass looks at the schedule
TAG = 'qorqut-workflow'


def zone_name(environ=None) -> str:
    """The owner's time zone: what the experience schedule reads, without its own workflow's override."""
    environ = os.environ if environ is None else environ
    return owner_zone({name: value for name, value in environ.items() if name != 'QORQUT_EXPERIENCE_TIMEZONE'})


def cron(environ=None) -> str | None:
    """The watch's cron expression, or None when it is switched off or the value is not one: a typing mistake must not
    run the watch at a time nobody chose."""
    environ = os.environ if environ is None else environ
    value = (environ.get(ENVIRONMENT) or '').strip() or DEFAULT
    if value.lower() in ('off', '0', 'false', 'no'):
        return None
    try:
        parse_cron(value)
    except RoutineError:
        LOG.warning('%s is not a five-field cron expression; the %s is not scheduled', ENVIRONMENT, TITLE)
        return None
    return value


def ordubashy(uow) -> dict:
    """The configured Ordubashy, the recipient of the report: its agent id and name, both None while there is none."""
    identity = configured_ordubashy(uow)
    if identity is None:
        return {'agent_id': None, 'name': None}
    found = uow.connection.execute('SELECT display_name FROM principals WHERE id=?', (identity,)).fetchone()
    return {'agent_id': identity, 'name': found['display_name'] if found else None}


def kickoff(opening: WatcherOpening) -> str:
    """The first message of a run's fresh conversation. It starts with a tag, so Chat never shows or indexes it as something
    the owner wrote."""
    lines = [f'Scheduled workflow: {TITLE}.',
             'This is a fresh conversation started for this run alone. Nobody is waiting for a reply.',
             'The opening below already holds this run, its window, the reads, the time now and Ordubashy.',
             'run_id is for logs only: the report takes none.',
             opening.model_dump_json(),
             'Start with watcher_window_read with no cursor, and go on with each next_cursor until it returns window_receipt.',
             'Do the work in your brief over this window, then call watcher_report_send once, in this shape:',
             '{"items": [{"kind": "...", "text": "...", "evidence": "...", "record": "...", "check_receipt": "..."}], '
             '"summary": "...", "window_receipt": "...", "idempotency_key": "..."}',
             'record is the id the item stands on: for unrecorded_ask the owner\'s message or a row of '
             'watcher_promises_list; for stalled_work a Task of watcher_stalled_list; for someone_waiting the agent\'s '
             'message. An owner\'s message and an agent\'s message each need the check_receipt that watcher_ask_check '
             'returned for it.',
             'Use a new idempotency_key for this report, never one from an earlier watch.',
             f'summary is always needed (1 to 4000 characters), also when items is []. items holds 0 to 12 entries; kind is '
             f'{", ".join(ITEM_KINDS)}; text and evidence are at most 600 characters each.']
    return f'<{TAG}>\n' + '\n'.join(lines) + f'\n</{TAG}>'


class Runs:
    def __init__(self, runtime, *, clock=None, monotonic=time.monotonic, spawn=None, environ=None, zone=None):
        self.runtime = runtime
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic
        self._environ, self._zone = environ, zone
        self._due_at = float('-inf')
        # Starting and watching the runs is the driver's; this class only shows it the table (``WatcherSource``).
        self.driver = FreshRuns(runtime, clock=self._clock, monotonic=monotonic, spawn=spawn)
        self.driver.register(WatcherSource(self))

    @property
    def zone(self):
        # Not kept: the owner can change the timezone setting while the service runs.
        return self._zone if self._zone is not None else zone_name(self._environ)

    def schedule(self) -> str | None:
        return cron(self._environ)

    @property
    def database(self):
        return self.runtime.database

    # ----- rows -------------------------------------------------------------------------------------------------------

    @staticmethod
    def running(uow):
        found = uow.connection.execute(f"SELECT id FROM {RUNS} WHERE state='running' ORDER BY started_at, id LIMIT 1").fetchone()
        return uow.repository(RUNS).get(found['id']) if found else None

    @staticmethod
    def window_start(uow, end: str, current: str | None = None) -> str:
        """Where a run reads from: 8 hours before its slot, whatever ran before."""
        return stamp(moment(end) - WINDOW)

    # ----- the opening ------------------------------------------------------------------------------------------------

    def opening(self, run) -> WatcherOpening:
        """What a running run starts with. The run's public id is drawn here, in a short write of its own, the first time."""
        with self.database.transaction(operation='watcher.opening') as uow:
            self.runtime.application.ensure_writes_open(uow)
            run_id = public_ids.public_id(uow.connection, 'record', run['id'])
        with self.database.read() as uow:
            recipient = ordubashy(uow)
            if recipient['agent_id'] is not None:
                # Named as ``watcher_run_get`` names it: by its public id, when it has one.
                recipient['agent_id'] = (public_ids.registered(uow.connection, recipient['agent_id'], 'record')
                                         or recipient['agent_id'])
            return WatcherOpening(run_id=run_id, window={'start': run['window_start'], 'end': run['window_end']},
                                  reads=self.reads(uow, run['agent_id']), now=timestamp(self._clock), ordubashy=recipient)

    def reads(self, uow, agent_id) -> list[str]:
        """The names of the reads the live policy allows this agent at Global."""
        application = self.runtime.application
        ctx = application.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)
        allowed = []
        for descriptor in application.registry.installed():
            if descriptor.effect_kind != 'read' or 'mcp' not in descriptor.exposure:
                continue
            try:
                decision = application.policy.resolve(ctx, descriptor, (), uow)
            except DomainError:
                continue                  # a global capability the agent does not hold
            if decision.mode == 'allow':
                allowed.append(descriptor.name)
        return allowed

    @staticmethod
    def finished_conversation(conn, agent_id: str, conversation_id: str) -> bool:
        """Whether this conversation of this agent is the one a ``done`` run was carried out in."""
        return conn.execute(f"SELECT 1 FROM {RUNS} WHERE state='done' AND agent_id=? AND conversation_id=? LIMIT 1",
                            (agent_id, conversation_id)).fetchone() is not None

    # ----- what is due ------------------------------------------------------------------------------------------------

    def due(self, uow, *, force: bool = False) -> list[str]:
        """Queue the run whose hour has passed. The caller owns the write transaction. Returns the ids it queued or moved to
        a newer slot. Nothing is queued while no Watcher is registered. Paced like ``nudges.paced``: the time is kept once
        the look has finished or failed, so a unit that is abandoned at its first write and run again looks again."""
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
        found = self.schedule()
        if found is None or active_role_holder(uow.connection, WATCHER_ROLE) is None:
            return []
        now, runs = self._clock(), uow.repository(RUNS)
        text = stamp(prev_slot(found, now, self.zone))
        newest = uow.connection.execute(f'SELECT max(slot) FROM {RUNS}').fetchone()[0]
        if newest is not None and newest >= text:
            return []
        waiting = uow.connection.execute(f"SELECT id FROM {RUNS} WHERE state='queued' ORDER BY slot LIMIT 1").fetchone()
        if waiting:
            runs.update(waiting['id'], {'slot': text, 'window_end': text, 'window_start': self.window_start(uow, text),
                                        'attempts': 0, 'conversation_id': None})
            return [waiting['id']]
        identity = new_id()
        runs.insert({'id': identity, 'state': 'queued', 'slot': text, 'window_start': self.window_start(uow, text),
                     'window_end': text, 'agent_id': None, 'conversation_id': None, 'attempts': 0, 'queued_at': stamp(now),
                     'started_at': None, 'seen_at': None, 'finished_at': None, 'result_json': None})
        return [identity]

    def step(self) -> None:
        """One look at the queue, by the fresh-conversation driver. Never waits and never raises: it runs on the backend's
        pass."""
        self.driver.step()


class WatcherSource(RunSource):
    """The Watcher's runs, as its fresh-conversation driver sees them. The one agent that can have a waiting run is the
    holder of the role; the states are the table's own, and so is the kickoff text."""

    name = 'watcher'
    label = 'Watcher run'
    operation = 'watcher.run'
    replaces_at_limit = True
    closes_finished = True
    restarts_idle = True

    def __init__(self, runs: Runs):
        self.runs = runs

    @staticmethod
    def _row(found):
        return dict(found) if found else None

    def agents(self, conn) -> list[str]:
        found = [row[0] for row in conn.execute(
            f"SELECT DISTINCT agent_id FROM {RUNS} WHERE state='running' AND agent_id IS NOT NULL ORDER BY agent_id")]
        if conn.execute(f"SELECT 1 FROM {RUNS} WHERE state='queued' LIMIT 1").fetchone():
            holder = active_role_holder(conn, WATCHER_ROLE)
            if holder and holder not in found:
                found.append(holder)
        found += [row[0] for row in conn.execute(
            f"SELECT DISTINCT agent_id FROM {RUNS} WHERE state='done' AND agent_id IS NOT NULL "
            "AND conversation_id IS NOT NULL ORDER BY agent_id") if row[0] not in found]
        return found

    def finished_conversation(self, conn, agent_id, conversation_id):
        return self.runs.finished_conversation(conn, agent_id, conversation_id)

    def running(self, conn, agent_id):
        return self._row(conn.execute(f"SELECT * FROM {RUNS} WHERE state='running' AND agent_id=? ORDER BY started_at, id LIMIT 1",
                                      (agent_id,)).fetchone())

    def waiting(self, conn, agent_id):
        if active_role_holder(conn, WATCHER_ROLE) != agent_id:
            return None
        return self._row(conn.execute(f"SELECT * FROM {RUNS} WHERE state='queued' ORDER BY slot, queued_at, id LIMIT 1").fetchone())

    def may_start(self, conn, run, agent_id):
        """A run waits while the product the Watcher runs on is at its usage limit: its turn would end at once."""
        now = self.runs._clock()
        limited = [name for name in account_state.PROVIDERS if account_state.limit(name, now)['reached']]
        if not limited:
            return True                     # the agent's client is not looked up for nothing: that can ask both CLIs
        runtime = self.runs.runtime
        profile = chat_store.active_profile(conn, agent_id, runtime.paths)
        # The client the session opener would open it with (``ManagedRuntime.ensure_open``).
        return profile is None or runtime.native_chat.opener.managed.client_for(profile) not in limited

    def mark_running(self, uow, run, agent_id, now):
        current = uow.repository(RUNS).get(run['id'])
        if current is None or current['state'] != 'queued' or Runs.running(uow) is not None:
            return None
        values = {'state': 'running', 'agent_id': agent_id, 'conversation_id': None, 'attempts': current['attempts'] + 1,
                  'started_at': now, 'seen_at': now,
                  'window_start': self.runs.window_start(uow, current['window_end'])}
        uow.repository(RUNS).update(run['id'], values)
        return {**current, **values}

    def mark_opened(self, uow, run, conversation_id, now):
        current = uow.repository(RUNS).get(run['id'])
        if current is not None and current['state'] == 'done' and not current['conversation_id']:
            # The Watcher reported before its conversation was recorded: it is still the one to close.
            uow.repository(RUNS).update(run['id'], {'conversation_id': conversation_id, 'seen_at': now})
            return True
        return self._change(uow, run, {'conversation_id': conversation_id, 'seen_at': now})

    def mark_seen(self, uow, run, now):
        return self._change(uow, run, {'seen_at': now})

    def mark_waiting(self, uow, run, *, clear_seen=False):
        return self._change(uow, run, {'state': 'queued', 'conversation_id': None, **({'seen_at': None} if clear_seen else {})})

    def mark_abandoned(self, uow, run, reason, code, now):
        return self._change(uow, run, {'state': 'abandoned', 'finished_at': now,
                                       'result_json': {'reason': reason, **({'code': code} if code else {})}})

    def kickoff(self, run):
        return kickoff(self.runs.opening(run))

    def key(self, run):
        return f'watcher:{run["id"]}:{run["slot"]}:{run["attempts"]}'     # a newer slot counts its attempts from 0 again

    @staticmethod
    def _change(uow, run, values) -> bool:
        """Change one run that is still running. False when it is not: the Watcher reported meanwhile."""
        current = uow.repository(RUNS).get(run['id'])
        if current is None or current['state'] != 'running':
            return False
        uow.repository(RUNS).update(run['id'], values)
        return True


__all__ = ['DEFAULT', 'ENVIRONMENT', 'Runs', 'TAG', 'TITLE', 'WatcherSource', 'cron', 'kickoff', 'moment', 'ordubashy', 'stamp', 'zone_name']