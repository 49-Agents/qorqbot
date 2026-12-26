"""``watcher_stalled_list``: the stalled Tasks, worked out by the server (docs/WATCHER.md §3).

A Task is stalled when it is open, not archived and not snoozed, nothing has happened on it for 24 hours, it is not the
owner's own to-do, it does not wait for the owner, it is not ``waiting`` for a due date still to come, and it has no open
sub-Task. It waits for the owner on a pending Signoff that a source link puts on it (what makes it ``needs_input``), or
when every open result is the owner's to act on; a report, or a card whose reply created the Task, does not make it wait.
A source-linked Signoff counts as activity with its latest change, a report only with the time it was raised.

Each run stands alone, so the clock decides which stalled Tasks a run names: those whose 24th hour without a change, any
7th day after it, or end of the due day in the owner's time zone falls inside the run's window. Nothing is stored.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import json
from zoneinfo import ZoneInfo

from qorqut_operations.records import public_ids
from qorqut_operations.tasks.outcomes import SETTLED
from qorqut_operations.tasks.schema import CLOSED_STATES
from qorqut_operations.tasks.types import attributes
from qorqut_operations.tasks.workers import People, project_workers

from qorqut.composition.public_ids import names
from qorqut.native_chat.fresh_runs import moment, stamp

from .promises import Promises
from .runs import zone_name

QUIET = timedelta(hours=24)          # without a change this long, a Task is stalled
AGAIN = timedelta(days=7)            # and a run names it again this often
LIMIT = 50
NEXT_STEP_MAX = 200

# The newest of everything that happened on a Task besides its own change.
ACTIVITY = ' UNION ALL '.join((
    "SELECT max(created_at) FROM thread_messages WHERE project_id IS :project AND item_type='task' AND item_id=:task",
    "SELECT max(created_at) FROM timeline_entries WHERE item_type='task' AND item_id=:task",
    'SELECT max(updated_at) FROM task_outcomes WHERE task_id=:task',
    'SELECT max(s.updated_at) FROM signoff_source_links l JOIN signoffs s ON s.id=l.signoff_id '
    "WHERE l.source_type='task' AND l.source_id=:task AND l.source_project_id IS :project",
    'SELECT max(s.updated_at) FROM signoff_about_tasks l JOIN signoffs s ON s.id=l.signoff_id WHERE l.task_id=:task',
    'SELECT max(s.created_at) FROM signoff_report_tasks r JOIN signoffs s ON s.id=r.signoff_id '
    'WHERE r.task_id=:task AND r.task_project_id IS :project'))


@dataclass(frozen=True)
class StalledTask:
    """One open Task as the rules see it. ``due_end`` is the instant its due day ends for the owner."""
    id: str
    project_id: str | None
    title: str
    status: str
    due: str | None
    due_end: datetime | None
    last_change: datetime
    next_step: str
    worker_ids: tuple[str, ...]


class Stalled:
    def __init__(self, runtime, *, zone=None, quiet=QUIET):
        self.runtime = runtime
        self.zone = zone                # the owner's, unless a test names one
        self.quiet = quiet              # none where only the waits count, as for ``inbox_list``'s idle work

    def reasons(self, ctx, rows, uow, now) -> list[tuple[str | None, StalledTask]]:
        """``(reason it is not stalled or None, the Task)`` for those of the open Task ``rows`` that ``ctx`` may read."""
        return self._judge(ctx, self._readable(ctx, rows, uow), now, uow)

    def all(self, ctx, uow, now) -> list[StalledTask]:
        """Every stalled Task ``ctx`` may read, in every scope."""
        marks = ','.join('?' for _ in CLOSED_STATES)
        rows = [dict(row) for row in uow.connection.execute(
            f'SELECT * FROM tasks WHERE status NOT IN ({marks}) AND archived=0 ORDER BY id', CLOSED_STATES)]
        return [task for reason, task in self.reasons(ctx, rows, uow, now) if reason is None]

    def due(self, ctx, uow, window, now) -> list[StalledTask]:
        """The stalled Tasks a run over ``window`` is to name: past due first, then the longest without a change."""
        return self._named(self.all(ctx, uow, now), window, now)

    def why_not(self, ctx, uow, task_id, now) -> str | None:
        """None when the Task is stalled now, else the reason in one short sentence."""
        found = public_ids.resolve(uow.connection, task_id)
        identity = found[1] if found and found[0] == 'task' else task_id
        rows = [dict(row) for row in uow.connection.execute('SELECT * FROM tasks WHERE id=?', (identity,))]
        rows = self._readable(ctx, rows, uow)
        if not rows:
            return 'There is no such Task that you may read'
        (reason, _), = self._judge(ctx, rows, now, uow)
        return reason

    def read(self, ctx, window, uow, now) -> dict:
        """The answer of ``watcher_stalled_list``."""
        stalled = self.all(ctx, uow, now)
        found = self._named(stalled, window, now)
        return {'items': self._items(found[:LIMIT], uow), 'total': len(found), 'more': len(found) > LIMIT,
                'stalled_now': len(stalled)}

    # ----- the rules ---------------------------------------------------------------------------------------------------

    def _readable(self, ctx, rows, uow) -> list[dict]:
        promises = Promises(self.runtime)
        places = {project: promises.allowed(ctx, project, 'tasks_get', uow) is not None
                  for project in {row['project_id'] for row in rows}}
        return [row for row in rows if places[row['project_id']]]

    def _judge(self, ctx, rows, now, uow) -> list[tuple[str | None, StalledTask]]:
        """``(reason it is not stalled or None, the Task)`` for each row. The pending input of all of them is read at once,
        by the same projection that makes a Task ``needs_input``."""
        if not rows:
            return []
        owner = People(uow).owner
        zone = ZoneInfo(self.zone or zone_name())
        judged = []
        for row in self.runtime.signoffs.sources.project_tasks(ctx, rows, uow):
            changes = [found[0] for found in uow.connection.execute(
                ACTIVITY, {'project': row['project_id'], 'task': row['id']}) if found[0]]
            task = StalledTask(
                id=row['id'], project_id=row['project_id'], title=row['title'], status=row['status'], due=row['due'],
                due_end=datetime.combine(date.fromisoformat(row['due']) + timedelta(days=1), time(), zone)
                if row['due'] else None,
                last_change=max(map(moment, [row['updated_at'], *changes])),
                next_step=attributes({'fields_json': json.loads(row['fields_json'])})['next_step'],
                worker_ids=tuple(json.loads(row['worker_ids_json'])))
            judged.append((self._reason(row, task, owner, now, uow), task))
        return judged

    def _reason(self, row, task, owner, now, uow) -> str | None:
        if task.status in CLOSED_STATES:
            return 'It is closed'
        if row['archived']:
            return 'It is archived'
        if row['snoozed_until'] and moment(row['snoozed_until']) > now:
            return f'It is snoozed until {row["snoozed_until"]}'
        if set(task.worker_ids) == {owner}:
            return 'It is the owner\'s own to-do'
        if row['input_needed']:
            cards = [request['id'] for request in row['input_requests'] if 'id' in request]
            if not cards:
                return 'It waits for the owner\'s answer on a card you cannot read'
            card = names(uow, [('record', cards[0])]).get(cards[0], cards[0])
            return f'It waits for the owner\'s answer on card {card}'
        actors = {found[0] for found in uow.connection.execute(
            'SELECT next_actor_id FROM task_outcomes WHERE task_id=? AND state NOT IN (?,?)', (task.id, *SETTLED))}
        if actors == {owner}:
            return 'It waits for the owner, who has to act on every open result'
        if task.status == 'waiting' and task.due_end and task.due_end > now:
            return f'It is waiting for its due date, {task.due}'
        marks = ','.join('?' for _ in CLOSED_STATES)
        if uow.connection.execute(
                f'SELECT 1 FROM tasks WHERE project_id IS ? AND parent_id=? AND status NOT IN ({marks}) AND archived=0 '
                'LIMIT 1', (task.project_id, task.id, *CLOSED_STATES)).fetchone():
            return 'It has open sub-Tasks, which are judged on their own'
        if self.quiet and now - task.last_change < self.quiet:
            return f'It changed at {stamp(task.last_change)}, less than 24 hours ago'
        return None

    @staticmethod
    def _named(stalled, window, now) -> list[StalledTask]:
        start, end = moment(window['start']), moment(window['end'])

        def named(task):
            first = task.last_change + QUIET
            # The newest of ``first``, ``first`` + 7 days, + 14 days ... that is not after the window's end.
            if first <= end and end - (end - first) % AGAIN > start:
                return True
            return task.due_end is not None and start < task.due_end <= end

        return sorted(filter(named, stalled), key=lambda task: (
            not (task.due_end and task.due_end <= now), task.last_change, task.id))

    # ----- the answer --------------------------------------------------------------------------------------------------

    @staticmethod
    def _items(tasks, uow) -> list[dict]:
        public = names(uow, [('task', task.id) for task in tasks])
        people = People(uow)
        items = []
        for task in tasks:
            project = task.project_id and uow.repository('projects').get(task.project_id)
            workers = project_workers(uow, {'worker_ids_json': task.worker_ids}, people)['workers']
            items.append({
                'id': public.get(task.id, task.id), 'title': task.title, 'project': project['name'] if project else None,
                'status': task.status, 'due': task.due, 'last_change': stamp(task.last_change),
                'next_step': task.next_step[:NEXT_STEP_MAX], 'workers': [people.marked(worker['id'], worker['display_name']) for worker in workers]})
        return items


__all__ = ['Stalled', 'StalledTask']
