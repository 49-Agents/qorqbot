"""What an agent conversation is told of the timelines above a Task, once per conversation.

A Task read through the agent tools carries the state of each Project level (the root Project down to the Task's own
Project, for a Task in a subproject), each parent Task and the Task itself. A level
this conversation already received at the same revision is replaced by one line that says since when. A write carries only
the levels this conversation does not hold as they are now, and nothing when it holds them all. The record
(``timeline_deliveries``) is kept per agent and conversation; only a new context (startup, clear, compact, fork) empties
it, while a recovering session or resume is the same conversation and keeps its record. A conversation that cannot be
identified gets every level in full and nothing is recorded. Global has no timeline, so nothing of it is sent: not with a
Task read and not in the start-up briefing.

A status read carries the Task's own level alone and names the levels above that hold something; a receipt-only read
carries none. A level counts as read only when its whole text stands in the answer that goes out: what is delivered inside
``answering`` waits until ``record_answered`` is given that answer.

A start text can hold the goal and decisions of Projects, but not their facts, progress or questions. What it told is a
record of its own (``STARTED``) beside a whole level's: the first read of such a Project sends the rest and points to the
start text for the goal and decisions, unless one of them was filed or removed since.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta

from qorqut_operations.application import Application
from qorqut_operations.application.plans import timestamp
from qorqut_operations.projects.hierarchy import lineage
from qorqut_operations.records import public_ids
from qorqut_operations.timeline import state as timeline_state

from qorqut.domains.timeline import Timeline

MAX_DEPTH = 50
RESET_EVENTS = frozenset({"startup", "clear", "compact", "fork"})
RETENTION = timedelta(days=30)
# The ``project_id`` of a record that says "the start text held this Project's goal and decisions". A whole level's record
# carries the Project's own id there.
STARTED = "start"
# Inside ``answering``: what was delivered and is not yet recorded, ``(agent, conversation, [(item, revision, text)])``.
_WAITING: ContextVar[list | None] = ContextVar("timeline_waiting", default=None)
logger = logging.getLogger(__name__)


@contextmanager
def answering():
    """What is delivered inside is not recorded yet but collected in the list yielded, for ``record_answered``."""
    waiting = []
    token = _WAITING.set(waiting)
    try:
        yield waiting
    finally:
        _WAITING.reset(token)


def _waits(agent, conversation, item, revision):
    """Whether an earlier call of the same batch already put this level into the answer."""
    return any((who, where) == (agent, conversation) and any(row[:2] == (item, revision) for row in sent)
               for who, where, sent in _WAITING.get() or ())


def _timeline_texts(value):
    """Every ``timeline`` text of an answer."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "timeline" and isinstance(item, str):
                yield item
            else:
                yield from _timeline_texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _timeline_texts(item)


class TimelineDelivery:
    def __init__(self, runtime):
        self.database = runtime.database
        self.timeline = getattr(runtime, "timeline", None)

    def start(self, agent_id, conversation_id, event, last_effective_config_id):
        """The conversation's start hook reported ``event``. Only a new context (startup, clear, compact, fork) empties the
        record; a resume, an ordinary prompt, or a recovering session is the same conversation and keeps its record. What the
        start text told stays through a startup: its record can be written before this hook is heard. A reset
        also drops the agent's rows older than 30 days, so conversations that never come back do not leave their record behind
        for good."""
        if event in RESET_EVENTS:
            self.reset(agent_id, conversation_id, keep_started=event == "startup")
            cutoff = (datetime.fromisoformat(timestamp().replace("Z", "+00:00")) - RETENTION).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            with self.database.transaction() as uow:
                Application.ensure_writes_open(uow)
                uow.connection.execute("DELETE FROM timeline_deliveries WHERE agent_id=? AND delivered_at<?", (agent_id, cutoff))
                uow.connection.execute("DELETE FROM inbox_conversation_deliveries WHERE agent_id=? AND delivered_at<?", (agent_id, cutoff))

    def reset(self, agent_id, conversation_id, *, keep_started=False):
        with self.database.transaction() as uow:
            Application.ensure_writes_open(uow)
            uow.connection.execute("DELETE FROM timeline_deliveries WHERE agent_id=? AND conversation_id=? AND NOT (? AND project_id=?)",
                                   (agent_id, conversation_id, keep_started, STARTED))
            uow.connection.execute("DELETE FROM inbox_conversation_deliveries WHERE agent_id=? AND conversation_id=?",
                                   (agent_id, conversation_id))

    @staticmethod
    def levels(task, uow):
        """``[(item, title)]`` from the top down to the Task: each Project level from the root Project down to the Task's own
        (none for a Global Task), each parent Task root first, the Task."""
        connection, project = uow.connection, task["project_id"]
        chain, seen, parent = [], {task["id"]}, task.get("parent_id")
        while parent and parent not in seen and len(seen) <= MAX_DEPTH:
            row = connection.execute("SELECT title, parent_id FROM tasks WHERE project_id IS ? AND id=?",
                                     (project, parent)).fetchone()
            if row is None:
                break
            seen.add(parent)
            chain.append(({"type": "task", "id": parent, "project_id": project}, row["title"]))
            parent = row["parent_id"]
        return (TimelineDelivery.project_levels(connection, project) + chain[::-1]
                + [({"type": "task", "id": task["id"], "project_id": project}, task["title"])])

    @staticmethod
    def project_levels(connection, project):
        """``[(item, name)]`` for each Project level from the root Project down to ``project`` (none for Global)."""
        if not project:
            return []
        # Every Project level from the root Project down to the Task's own: each is its own level.
        rows = lineage(connection, project) or [{"id": project, "name": None}]
        return [({"type": "project", "id": row["id"], "project_id": row["id"]}, row["name"]) for row in rows]

    @staticmethod
    def level(uow, agent, conversation, item, title, *, timeline=None, ctx=None):
        """``(text, revision or None)``: the level as it is sent now, and the revision to record when it is sent in full."""
        connection = uow.connection
        held = timeline_state.state(connection, item)
        revision = held["revision"]
        if revision == 0:
            return timeline_state.heading(held, title), None

        def recorded(project):
            return connection.execute(
                "SELECT revision, delivered_at FROM timeline_deliveries WHERE agent_id=? AND conversation_id=? AND item_type=? "
                "AND item_id=? AND project_id=?", (agent, conversation, item["type"], item["id"], project)
            ).fetchone() if conversation else None
        row = recorded(item["project_id"] or "")
        if row is not None and row["revision"] == revision:
            return (f'{timeline_state.heading(held, title)}: unchanged since {row["delivered_at"][11:16]}; '
                    "timeline_get reads it again"), None
        if conversation and _waits(agent, conversation, item, revision):
            return f"{timeline_state.heading(held, title)}: above in this answer", None
        if timeline_state.empty(held):
            # Everything filed here was removed: say so, or the conversation keeps believing what it was told before.
            return f"{timeline_state.heading(held, title)} — nothing holds now (revision {revision})", revision
        started = recorded(STARTED) if row is None and item["type"] == "project" else None
        if started is not None and not any(entry["kind"] in ("goal", "decision") and entry["sequence"] > started["revision"]
                                           for entry in timeline_state.entry_rows(connection, item)):
            held = {**held, "goal": None, "decisions": []}
            if timeline_state.empty(held):
                return f"{timeline_state.heading(held, title)}: as your start text says; timeline_get reads it again", None
            return (timeline_state.render(held, title, public=Timeline.state_names(uow, held))
                    + "\nGoal and decisions: as your start text says"), revision
        # An agent ID alone cannot distinguish a direct call from a delegation.
        briefs = timeline.visible_briefs(ctx, item, uow) if timeline and ctx and item["type"] == "task" else []
        further = Timeline.further_reading(item, uow, briefs=briefs)
        return timeline_state.render(held, title, further, Timeline.state_names(uow, held)), revision

    def record(self, agent, conversation, sent):
        if not conversation or not sent:
            return
        now = timestamp()
        with self.database.transaction() as uow:
            Application.ensure_writes_open(uow)
            for item, revision, *_ in sent:
                uow.connection.execute(
                    "INSERT INTO timeline_deliveries(agent_id,conversation_id,item_type,item_id,project_id,revision,delivered_at) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(agent_id,conversation_id,item_type,item_id,project_id) "
                    "DO UPDATE SET revision=excluded.revision, delivered_at=excluded.delivered_at",
                    (agent, conversation, item["type"], item["id"], item["project_id"] or "", revision, now))

    def started(self, agent, conversation, projects):
        """The start text of ``conversation`` held the goal and decisions of ``projects``: ``{project id: revision}``."""
        self.record(agent, conversation, [({"type": "project", "id": project, "project_id": STARTED}, revision)
                                          for project, revision in projects.items()])

    def build(self, agent, conversation, task, *, ctx=None, news=False):
        """``(lines, sent)``: the text of each level above and including ``task`` and ``(item, revision, text)`` of each sent
        in full, which is what a record must hold. Reads only."""
        return self.build_levels(agent, conversation, lambda uow: self.levels(task, uow), ctx=ctx, news=news)

    def build_levels(self, agent, conversation, levels, *, ctx=None, news=False):
        """``build`` for any ``levels(uow)``: the Task's chain, or the levels of a Project alone. With ``news``, only the
        levels this conversation does not hold as they are now."""
        sent, lines = [], []
        with self.database.read() as uow:
            for item, title in levels(uow):
                text, revision = self.level(uow, agent, conversation, item, title, timeline=self.timeline, ctx=ctx)
                if revision is not None:
                    sent.append((item, revision, text))
                elif news:
                    continue
                lines.append(text)
        return lines, sent

    def deliver(self, agent, conversation, lines, sent):
        """The chain text. What it holds in full counts as read at once, or inside ``answering`` once the answer that goes
        out holds it."""
        waiting = _WAITING.get()
        if waiting is None:
            self._record_or_log(agent, conversation, sent)
        elif conversation and sent:
            waiting.append((agent, conversation, sent))
        return "\n\n".join(lines)

    def _record_or_log(self, agent, conversation, sent):
        """A record that cannot be written is logged and does not cost the agent the text: the levels it holds in full are
        still true, and the next read sends them again."""
        try:
            self.record(agent, conversation, sent)
        except Exception:
            logger.exception("Timeline delivery record failed for agent %s", agent)

    def record_answered(self, waiting, answer):
        """Record what of ``waiting`` stands whole in ``answer``, the result as it goes out. A level that was cut or left
        out of it stays unread, and the next read sends it again."""
        texts = list(_timeline_texts(answer))
        for agent, conversation, sent in waiting:
            self._record_or_log(agent, conversation, [row for row in sent if any(row[2] in text for text in texts)])

    def status_read(self, agent, conversation, task, ctx=None, news=False):
        """``(text, above)`` for a status read. ``text`` is the Task's own level: ``None`` when nothing was ever filed on it
        and, with ``news``, when this conversation holds it as it is. ``above`` is ``{"unseen": [...], "unchanged": [...]}``,
        the headings of the levels above that hold something, without the empty lists."""
        above = {"unseen": [], "unchanged": []}
        with self.database.read() as uow:
            *levels, own = self.levels(task, uow)
            for item, title in levels:
                if timeline_state.revision(uow.connection, item):
                    unseen = self.level(uow, agent, conversation, item, title)[1] is not None
                    above["unseen" if unseen else "unchanged"].append(timeline_state.heading({"item": item}, title))
            filed = timeline_state.revision(uow.connection, own[0])
        lines, sent = self.build_levels(agent, conversation, lambda uow: [own] if filed else [], ctx=ctx, news=news)
        return (self.deliver(agent, conversation, lines, sent) if lines else None,
                {key: names for key, names in above.items() if names})

    def unseen(self, agent, conversation, task):
        """Whether the Task's own level holds something this conversation has not been sent. Records nothing."""
        with self.database.read() as uow:
            item, title = self.levels(task, uow)[-1]
            return self.level(uow, agent, conversation, item, title)[1] is not None

    def chain(self, agent, conversation, task, ctx=None, news=False):
        """The text of the levels above and including ``task`` (a Task read's ``{id, project_id, parent_id, title}``); for a
        write (``news``) of the levels this conversation does not hold as they are now, empty when it holds them all."""
        lines, sent = self.build(agent, conversation, task, ctx=ctx, news=news)
        return self.deliver(agent, conversation, lines, sent)

    def project_chain(self, agent, conversation, project_id, ctx=None):
        """What a write on a Project carries: the Project levels from the root down to ``project_id`` that this conversation
        does not hold as they are now. Empty text for Global, which has no timeline."""
        lines, sent = self.build_levels(agent, conversation,
                                        lambda uow: self.project_levels(uow.connection, project_id), ctx=ctx, news=True)
        return self.deliver(agent, conversation, lines, sent)

    def source_chain(self, agent, conversation, source, ctx=None):
        """What a write carries for the source it names: a Task (its chain) or a Project (its levels). The source arrives
        as the agent wrote it, possibly by public id, so it is resolved to the stored record first. ``None`` for any other
        source, or one that cannot be found."""
        kind = source.get("type")
        if kind not in {"project", "task"} or not isinstance(source.get("id"), str):
            return None
        with self.database.read() as uow:
            connection = uow.connection
            identity = self.stored(connection, source["id"])
            if kind == "project":
                if connection.execute("SELECT 1 FROM projects WHERE id=?", (identity,)).fetchone() is None:
                    return None
            else:
                project = source.get("project_id")
                project = self.stored(connection, project) if isinstance(project, str) else None
                task = self.task_row(identity, project, uow)
                if task is None:
                    return None
        return self.project_chain(agent, conversation, identity, ctx=ctx) if kind == "project" else self.chain(
            agent, conversation, task, ctx=ctx, news=True)

    @staticmethod
    def stored(connection, value):
        """The id a record is stored under: ``value`` itself unless it is a public id (or differs in case) of a record."""
        found = public_ids.resolve(connection, value)
        return found[1] if found is not None else value

    def task_row(self, task_id, project_id=None, uow=None):
        """``{id, project_id, parent_id, title}`` of a stored Task, or ``None``. Reads only."""
        if uow is None:
            with self.database.read() as uow:
                return self.task_row(task_id, project_id, uow)
        rows = uow.connection.execute("SELECT id, project_id, parent_id, title FROM tasks WHERE id=?", (task_id,)).fetchall()
        rows = [row for row in rows if row["project_id"] == project_id] if project_id else rows
        return dict(rows[0]) if rows else None

    def chain_if_changed(self, agent, conversation, task, ctx=None):
        """The chain for a read that came back ``not_modified``: the Task itself is unchanged, but a parent Task or the Project
        may not be. ``None`` when this conversation already holds every level as it is now, so the short result stays
        short; the full chain when the conversation is unknown, as for an ordinary read."""
        lines, sent = self.build(agent, conversation, task, ctx=ctx)
        if conversation and not sent:
            return None
        return self.deliver(agent, conversation, lines, sent)
