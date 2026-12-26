"""The Watcher has its own driver: its runs neither wait for nor hold back the Learning Applier's."""
from __future__ import annotations

from datetime import timedelta
import logging
import os
import time

from qorqut_operations.application.plans import timestamp
from qorqut_operations.background.schedule import prev_slot
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.records import public_ids

from qorqut import account_state
from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import WATCHER_ROLE
from qorqut.experience.access import display_name
from qorqut.experience.runs import TAG, RoleSource, RunQueue, cron_from, first_run, new_run, tagged, zone_name as owner_zone
from qorqut.intake_contracts import WatcherOpening
from qorqut.management.identity import configured_ordubashy
from qorqut.native_chat import store as chat_store
from qorqut.native_chat.fresh_runs import FreshRuns, moment, stamp
from qorqut.scheduled_view.common import next_cron_times

from .schema import ITEM_KINDS, RUNS

LOG = logging.getLogger(__name__)

ENVIRONMENT = 'QORQUT_WATCHER_AT'
DEFAULT = '0 */4 * * *'
TITLE = 'watch'
WINDOW = timedelta(hours=8)


def zone_name(environ=None) -> str:
    environ = os.environ if environ is None else environ
    return owner_zone({name: value for name, value in environ.items() if name != 'QORQUT_EXPERIENCE_TIMEZONE'})


def cron(environ=None) -> str | None:
    return cron_from(os.environ if environ is None else environ, ENVIRONMENT, DEFAULT, TITLE, LOG)


def ordubashy(uow) -> dict:
    identity = configured_ordubashy(uow)
    return {'agent_id': identity, 'name': None if identity is None else display_name(uow, identity)}


def kickoff(opening: WatcherOpening) -> str:
    return tagged([
        f'Scheduled workflow: {TITLE}.',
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
        f'{", ".join(ITEM_KINDS)}; text and evidence are at most 600 characters each.'])


class Runs(RunQueue):
    def __init__(self, runtime, *, clock=None, monotonic=time.monotonic, spawn=None, environ=None, zone=None):
        super().__init__(runtime, clock=clock, monotonic=monotonic, environ=environ, zone=zone)
        self.driver = FreshRuns(runtime, clock=self._clock, monotonic=monotonic, spawn=spawn)
        self.driver.register(WatcherSource(self))

    @property
    def zone(self):
        return self._zone if self._zone is not None else zone_name(self._environ)

    def schedule(self) -> str | None:
        return cron(self._environ)

    def next_run_at(self) -> str | None:
        """The next slot of the schedule, None when there is none."""
        schedule = self.schedule()
        upcoming = next_cron_times(schedule, self.zone, self._clock()) if schedule else []
        return upcoming[0] if upcoming else None

    @staticmethod
    def running(uow):
        return first_run(uow, RUNS, "state='running'", order='started_at, id')

    @staticmethod
    def window_start(end: str) -> str:
        return stamp(moment(end) - WINDOW)

    def opening(self, run) -> WatcherOpening:
        """Draws the run's public id, in a short write of its own, the first time."""
        with self.database.transaction(operation='watcher.opening') as uow:
            self.runtime.application.ensure_writes_open(uow)
            run_id = public_ids.public_id(uow.connection, 'record', run['id'])
        with self.database.read() as uow:
            recipient = ordubashy(uow)
            if recipient['agent_id'] is not None:
                # Named as ``watcher_run_get`` names it.
                recipient['agent_id'] = (public_ids.registered(uow.connection, recipient['agent_id'], 'record')
                                         or recipient['agent_id'])
            return WatcherOpening(run_id=run_id, window={'start': run['window_start'], 'end': run['window_end']},
                                  reads=self.reads(uow, run['agent_id']), now=timestamp(self._clock), ordubashy=recipient)

    def reads(self, uow, agent_id) -> list[str]:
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
        return conn.execute(f"SELECT 1 FROM {RUNS} WHERE state='done' AND agent_id=? AND conversation_id=? LIMIT 1",
                            (agent_id, conversation_id)).fetchone() is not None

    def _due(self, uow) -> list[str]:
        found = self.schedule()
        if found is None or active_role_holder(uow.connection, WATCHER_ROLE) is None:
            return []
        now, runs = self._clock(), uow.repository(RUNS)
        text = stamp(prev_slot(found, now, self.zone))
        newest = uow.connection.execute(f'SELECT max(slot) FROM {RUNS}').fetchone()[0]
        if newest is not None and newest >= text:
            return []
        waiting = first_run(uow, RUNS, "state='queued'")
        if waiting:
            # A waiting run moves to the newer slot and starts over with both its conversations.
            runs.update(waiting['id'], {'slot': text, 'window_end': text, 'window_start': self.window_start(text),
                                        'attempts': 0, 'conversation_id': None})
            return [waiting['id']]
        identity = new_id()
        runs.insert(new_run(identity, text, self.window_start(text), stamp(now)))
        return [identity]

    def step(self) -> None:
        self.driver.step()


class WatcherSource(RoleSource):
    name = 'watcher'
    label = 'Watcher run'
    operation = 'watcher.run'
    replaces_at_limit = True
    closes_finished = True
    restarts_idle = True
    table = RUNS
    role = WATCHER_ROLE

    def agents(self, conn) -> list[str]:
        found = super().agents(conn)
        found += [row[0] for row in conn.execute(
            f"SELECT DISTINCT agent_id FROM {RUNS} WHERE state='done' AND agent_id IS NOT NULL "
            "AND conversation_id IS NOT NULL ORDER BY agent_id") if row[0] not in found]
        return found

    def finished_conversation(self, conn, agent_id, conversation_id):
        return self.runs.finished_conversation(conn, agent_id, conversation_id)

    def may_start(self, conn, run, agent_id):
        """A run waits while its product is at its usage limit: its turn would end at once."""
        now = self.runs._clock()
        limited = [name for name in account_state.PROVIDERS if account_state.limit(name, now)['reached']]
        if not limited:
            return True                     # the agent's client is not looked up for nothing: that can ask both CLIs
        runtime = self.runs.runtime
        profile = chat_store.active_profile(conn, agent_id, runtime.paths)
        return profile is None or runtime.native_chat.opener.managed.client_for(profile) not in limited

    def window_start(self, uow, run):
        return self.runs.window_start(run['window_end'])

    def mark_opened(self, uow, run, conversation_id, now):
        repository = uow.repository(RUNS)
        current = repository.get(run['id'])
        if current is not None and current['state'] == 'done' and not current['conversation_id']:
            # The Watcher reported before its conversation was recorded: it is still the one to close.
            repository.update(run['id'], {'conversation_id': conversation_id, 'seen_at': now})
            return True
        return super().mark_opened(uow, run, conversation_id, now)

    def kickoff(self, run):
        return kickoff(self.runs.opening(run))

    def key(self, run):
        return f'watcher:{run["id"]}:{run["slot"]}:{run["attempts"]}'     # a newer slot counts its attempts from 0 again
