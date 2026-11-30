"""The wake-up note: a direct message or a mention in Slack becomes one inbox event for the bound Ordubashy.

``wakes`` decides which Slack messages count; ``Notes.message`` is the listener's ``on_message``. The note is an ordinary inbox
event written through the core ``emit_event`` (as a due reminder is), so the existing nudge backend announces it under the
usual availability and Focus rules. Its summary names the sender and the conversation and carries NO message text: Ordubashy
reads the message with ``slack_messages``. A redelivered event (same conversation and timestamp) writes nothing, also after a
restart, because the event row itself is the record of delivery. Every direct message and mention gets its own note,
whether or not Ordubashy is running or has read the earlier ones: the listener belongs to the service, not to his session.

``source_handler`` makes the event visible to the bound, active, Global Ordubashy and to nobody else."""

from __future__ import annotations

from collections import OrderedDict
import logging
import threading

from qorqut_operations.contracts import DomainError
from qorqut_operations.discussion import emit_event

from . import access, client, store

LOG = logging.getLogger(__name__)

SOURCE_TYPE = "slack_messages"
EVENT_TYPE = "slack_message"
OK_SUBTYPES = {None, "", "file_share", "thread_broadcast"}
NAME_LIMIT = 60
CACHE_LIMIT = 512
UNKNOWN_PERSON, UNKNOWN_CHANNEL = "someone", "a channel"


def wakes(event, self_user_id) -> str | None:
    """``"direct_message"`` (a direct or group direct message), ``"mention"`` (the text contains ``<@SELF_ID>``) or None.
    None for the owner's own messages, bot messages, edits, deletions and any other subtype; ``@channel`` and ``@here`` do
    not wake."""
    if not isinstance(event, dict) or not self_user_id:
        return None
    if event.get("user_id") == self_user_id or event.get("bot") or event.get("subtype") == "bot_message":
        return None
    if event.get("subtype") not in OK_SUBTYPES:
        return None
    if event.get("channel_type") in ("im", "mpim"):
        return "direct_message"
    if f"<@{self_user_id}>" in (event.get("text") or ""):
        return "mention"
    return None


def _clean(name, fallback) -> str:
    text = " ".join(str(name or "").split())[:NAME_LIMIT]
    return text or fallback


def source_handler(resolve):
    """``SourceHandler("slack_messages")`` whose visibility asks ``resolve()`` for the live ``Notes`` (None before the
    extension is installed: nothing is visible then)."""
    from qorqut.extensions import SourceHandler

    def event_visible(service, ctx, row, uow):
        notes = resolve()
        return bool(notes is not None and notes.visible(ctx, row, uow))
    return SourceHandler(SOURCE_TYPE, event_visible=event_visible)


class Notes:
    """``Notes(runtime)``: ``runtime.database`` and ``runtime.paths`` (``instance_root``)."""

    def __init__(self, runtime, *, client_factory=client.Slack):
        self.runtime, self.client_factory = runtime, client_factory
        self.names = OrderedDict()
        self.guard = threading.Lock()

    def source_handler(self):
        return source_handler(lambda: self)

    def visible(self, ctx, row, uow) -> bool:
        """Only the bound, active, Global Ordubashy in person, and only for a Global event."""
        return bool(row["project_id"] is None and ctx.principal_kind == "agent" and ctx.delegation_assignment_id is None
                    and access.bound_agent(self.runtime.paths, uow) == ctx.principal_id)

    # -- names -------------------------------------------------------------------------------------------------------
    def _cached(self, key, fetch, fallback):
        with self.guard:
            if key in self.names:
                self.names.move_to_end(key)
                return self.names[key]
        try:
            value = _clean(fetch(), fallback)
        except Exception:  # noqa: BLE001 - a name that cannot be resolved never stops the note
            return fallback
        with self.guard:
            self.names[key] = value
            while len(self.names) > CACHE_LIMIT:
                self.names.popitem(last=False)
        return value

    def person(self, slack, team_id, user_id) -> str:
        if not user_id:
            return UNKNOWN_PERSON
        return self._cached(("user", team_id, user_id), lambda: slack.user(user_id)["name"], UNKNOWN_PERSON)

    def channel(self, slack, team_id, channel_id) -> str:
        return self._cached(("channel", team_id, channel_id), lambda: slack.info(channel_id)["name"], UNKNOWN_CHANNEL)

    # -- the note ----------------------------------------------------------------------------------------------------
    def message(self, event) -> int | None:
        """Write the note for one Slack message event when it wakes the owner's Ordubashy; returns the inbox event id, or
        None when nothing was written (not a wake-up, a redelivery, nobody eligible, no connection)."""
        try:
            record = store.load(self.runtime.paths.instance_root)
        except DomainError:
            return None
        reason = wakes(event, record["user_id"]) if record else None
        if reason is None or not event.get("channel_id") or not event.get("ts"):
            return None
        source_id = f"{event['channel_id']}:{event['ts']}"
        if self._known(source_id):
            return None
        slack = self.client_factory(record["user_token"])
        team = record["team_id"]
        who = self.person(slack, team, event.get("user_id"))
        where = "" if reason == "direct_message" else " in #" + self.channel(slack, team, event["channel_id"])
        thread = event.get("thread_ts")
        about = f", thread {thread}" if thread and thread != event["ts"] else ""
        kind = ("Slack group direct message from" if event.get("channel_type") == "mpim" else "Slack direct message from"
                ) if reason == "direct_message" else "Slack mention by"
        summary = f"{kind} {who}{where}: read it with slack_messages (conversation {event['channel_id']}{about})"
        with self.runtime.database.transaction() as uow:
            agent_id = access.bound_agent(self.runtime.paths, uow)
            if agent_id is None or self._known(source_id, uow):
                return None
            return emit_event(uow, project_id=None, source_type=SOURCE_TYPE, source_id=source_id, source_revision=1,
                              actor_id=None, event_type=EVENT_TYPE, summary=summary, required=[agent_id],
                              visibility={"conversation_id": event["channel_id"], "reason": reason})

    def _known(self, source_id, uow=None) -> bool:
        query = "SELECT 1 FROM inbox_events WHERE source_type=? AND source_id=? LIMIT 1"
        if uow is not None:
            return uow.connection.execute(query, (SOURCE_TYPE, source_id)).fetchone() is not None
        with self.runtime.database.read() as unit:
            return unit.connection.execute(query, (SOURCE_TYPE, source_id)).fetchone() is not None
