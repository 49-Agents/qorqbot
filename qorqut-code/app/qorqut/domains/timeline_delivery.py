import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta

from qorqut.domains.timeline import Timeline
from qorqut_operations.application import Application
from qorqut_operations.application.plans import timestamp
from qorqut_operations.projects.hierarchy import lineage
from qorqut_operations.records import public_ids
from qorqut_operations.timeline import state as timeline_state

MAX_DEPTH = 50
RETENTION = timedelta(days=30)
# The ``project_id`` of a record that says "the start text held this Project's goal and decisions". A whole level's record
# carries the Project's own id there.
STARTED = "start"
# Inside ``answering``: what was delivered and is not yet recorded, ``(agent, conversation, [(item, revision, text)])``.
_WAITING: ContextVar[list | None] = ContextVar("timeline_waiting", default=None)
logger = logging.getLogger(__name__)


def _item(kind, identity, project):
    return {"type": kind, "id": identity, "project_id": project}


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
    """Sends each timeline level to a conversation once per revision; ``timeline_deliveries`` keeps what was sent in full. A
    conversation without an id gets every level in full and is not recorded."""

    def __init__(self, runtime):
        self.database = runtime.database
        self.timeline = getattr(runtime, "timeline", None)

    def _forget(self, where, *params, spare=("", ())):
        """Delete the agent's delivery records that match ``where``; ``spare`` is a further ``(condition, values)`` for the
        timeline records alone."""
        with self.database.transaction() as uow:
            Application.ensure_writes_open(uow)
            for table, (kept, values) in (("timeline_deliveries", spare), ("inbox_conversation_deliveries", ("", ()))):
                uow.connection.execute(f"DELETE FROM {table} WHERE agent_id=? AND {where}{kept}", (*params, *values))

    def start(self, agent_id, conversation_id, event, last_effective_config_id):
        """Only an event that empties the context forgets what was sent; it also prunes the agent's old conversations. What the
        start text told stays through a startup: its record can be written before this hook is heard."""
        if event in ("startup", "clear", "compact", "fork"):
            self.reset(agent_id, conversation_id, keep_started=event == "startup")
            cutoff = datetime.fromisoformat(timestamp().replace("Z", "+00:00")) - RETENTION
            self._forget("delivered_at<?", agent_id, cutoff.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))

    def reset(self, agent_id, conversation_id, *, keep_started=False):
        self._forget("conversation_id=?", agent_id, conversation_id,
                     spare=(" AND NOT (? AND project_id=?)", (keep_started, STARTED)))

    @staticmethod
    def levels(task, uow):
        """``[(item, title)]`` from the root Project over the parent Tasks down to the Task."""
        project, parents, seen, parent = task["project_id"], [], {task["id"]}, task.get("parent_id")
        while parent and parent not in seen and len(seen) <= MAX_DEPTH and (row := uow.connection.execute(
                "SELECT title, parent_id FROM tasks WHERE project_id IS ? AND id=?", (project, parent)).fetchone()):
            seen.add(parent)
            parents.insert(0, (_item("task", parent, project), row["title"]))
            parent = row["parent_id"]
        return [*TimelineDelivery.project_levels(uow.connection, project), *parents,
                (_item("task", task["id"], project), task["title"])]

    @staticmethod
    def project_levels(connection, project):
        if not project:
            return []
        return [(_item("project", row["id"], row["id"]), row["name"])
                for row in lineage(connection, project) or [{"id": project, "name": None}]]

    @staticmethod
    def level(uow, agent, conversation, item, title, *, timeline=None, ctx=None):
        """``(text, revision)`` to send now; the revision is None when nothing needs recording."""
        held = timeline_state.state(uow.connection, item)
        revision, heading = held["revision"], timeline_state.heading(held, title)
        if revision == 0:
            return heading, None

        def recorded(project):
            return uow.connection.execute(
                "SELECT revision, delivered_at FROM timeline_deliveries WHERE agent_id=? AND conversation_id=? AND item_type=? "
                "AND item_id=? AND project_id=?", (agent, conversation, item["type"], item["id"], project)
            ).fetchone() if conversation else None

        row = recorded(item["project_id"] or "")
        if row and row["revision"] == revision:
            return f"{heading}: unchanged since {row['delivered_at'][11:16]}; timeline_get reads it again", None
        if conversation and _waits(agent, conversation, item, revision):
            return f"{heading}: above in this answer", None
        if timeline_state.empty(held):
            # Everything filed here was removed: say so, or the conversation keeps believing what it was told before.
            return f"{heading} — nothing holds now (revision {revision})", revision
        started = recorded(STARTED) if row is None and item["type"] == "project" else None
        if started and not any(entry["kind"] in ("goal", "decision") and entry["sequence"] > started["revision"]
                               for entry in timeline_state.entry_rows(uow.connection, item)):
            held = {**held, "goal": None, "decisions": []}
            if timeline_state.empty(held):
                return f"{heading}: as your start text says; timeline_get reads it again", None
            return (timeline_state.render(held, title, public=Timeline.state_names(uow, held))
                    + "\nGoal and decisions: as your start text says"), revision
        briefs = timeline.visible_briefs(ctx, item, uow) if timeline and ctx and item["type"] == "task" else []
        return timeline_state.render(held, title, Timeline.further_reading(item, uow, briefs=briefs),
                                     Timeline.state_names(uow, held)), revision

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
        return self.build_levels(agent, conversation, lambda uow: self.levels(task, uow), ctx=ctx, news=news)

    def build_levels(self, agent, conversation, levels, *, ctx=None, news=False):
        """``(lines, sent)`` of ``levels(uow)``: every level's text, and ``(item, revision, text)`` of each sent in full, which is
        what a record must hold. With ``news``, only the levels this conversation does not hold as they are now. Reads only."""
        lines, sent = [], []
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
        return self.deliver(agent, conversation, *self.build(agent, conversation, task, ctx=ctx, news=news))

    def project_chain(self, agent, conversation, project_id, ctx=None):
        """What a write on a Project carries: the Project levels from the root down to ``project_id`` that this conversation
        does not hold as they are now. Empty text for Global, which has no timeline."""
        return self.deliver(agent, conversation, *self.build_levels(
            agent, conversation, lambda uow: self.project_levels(uow.connection, project_id), ctx=ctx, news=True))

    def source_chain(self, agent, conversation, source, ctx=None):
        """What a write carries for the Task or Project it names as its source, by stored or public id; None for anything else."""
        kind, identity, project = source.get("type"), source.get("id"), source.get("project_id")
        if kind not in ("project", "task") or not isinstance(identity, str):
            return None
        with self.database.read() as uow:
            identity = self.stored(uow.connection, identity)
            if kind == "task":
                found = self.task_row(identity, self.stored(uow.connection, project) if isinstance(project, str) else None, uow)
            else:
                found = uow.connection.execute("SELECT 1 FROM projects WHERE id=?", (identity,)).fetchone()
        if found is None:
            return None
        return (self.chain(agent, conversation, found, ctx=ctx, news=True) if kind == "task"
                else self.project_chain(agent, conversation, identity, ctx=ctx))

    @staticmethod
    def stored(connection, value):
        """The stored id behind a public id (in any case); any other value as it is."""
        found = public_ids.resolve(connection, value)
        return value if found is None else found[1]

    def task_row(self, task_id, project_id=None, uow=None):
        if uow is None:
            with self.database.read() as uow:
                return self.task_row(task_id, project_id, uow)
        rows = uow.connection.execute("SELECT id, project_id, parent_id, title FROM tasks WHERE id=?", (task_id,)).fetchall()
        return next((dict(row) for row in rows if not project_id or row["project_id"] == project_id), None)

    def chain_if_changed(self, agent, conversation, task, ctx=None):
        """``chain``, or None when this conversation already holds every level as it is now."""
        lines, sent = self.build(agent, conversation, task, ctx=ctx)
        return self.deliver(agent, conversation, lines, sent) if sent or not conversation else None
