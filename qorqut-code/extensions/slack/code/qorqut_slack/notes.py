from __future__ import annotations

from collections import OrderedDict
import threading

from qorqut_operations.contracts import DomainError
from qorqut_operations.discussion import emit_event

from . import access, client, store

SOURCE_TYPE = "slack_messages"
EVENT_TYPE = "slack_message"
OK_SUBTYPES = {None, "", "file_share", "thread_broadcast"}
NAME_LIMIT = 60
CACHE_LIMIT = 512
UNKNOWN_PERSON, UNKNOWN_CHANNEL = "someone", "a channel"


def wakes(event, self_user_id) -> str | None:
    """``"direct_message"``, ``"mention"`` or None."""
    if (not isinstance(event, dict) or not self_user_id or event.get("user_id") == self_user_id or event.get("bot")
            or event.get("subtype") not in OK_SUBTYPES):
        return None
    if event.get("channel_type") in ("im", "mpim"):
        return "direct_message"
    return "mention" if f"<@{self_user_id}>" in (event.get("text") or "") else None


def source_handler(resolve):
    """``resolve()`` gives the live Notes, or None before install."""
    from qorqut.extensions import SourceHandler

    def event_visible(service, ctx, row, uow):
        notes = resolve()
        return bool(notes is not None and notes.visible(ctx, row, uow))
    return SourceHandler(SOURCE_TYPE, event_visible=event_visible)


class Notes:
    def __init__(self, runtime, *, client_factory=client.Slack):
        self.runtime, self.client_factory = runtime, client_factory
        self.names, self.guard = OrderedDict(), threading.Lock()

    def source_handler(self):
        return source_handler(lambda: self)

    def visible(self, ctx, row, uow) -> bool:
        return bool(row["project_id"] is None and ctx.principal_kind == "agent"
                    and access.bound_agent(self.runtime.paths, uow) == ctx.principal_id)

    def _cached(self, key, fetch, fallback):
        with self.guard:
            if key in self.names:
                self.names.move_to_end(key)
                return self.names[key]
        try:
            value = " ".join(str(fetch() or "").split())[:NAME_LIMIT] or fallback
        except Exception:  # an unresolvable name never stops the note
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

    def message(self, event) -> int | None:
        """The listener's ``on_message``; returns the id of the inbox event written."""
        try:
            record = store.load(self.runtime.paths.instance_root)
        except DomainError:
            return None
        reason = wakes(event, record["user_id"]) if record else None
        if reason is None or not event.get("channel_id") or not event.get("ts"):
            return None
        conversation, team = event["channel_id"], record["team_id"]
        source_id = f"{conversation}:{event['ts']}"
        with self.runtime.database.read() as uow:
            if self._known(uow, source_id):
                return None
        slack = self.client_factory(record["user_token"])
        who = self.person(slack, team, event.get("user_id"))
        direct = reason == "direct_message"
        where = "" if direct else " in #" + self.channel(slack, team, conversation)
        kind = ("Slack mention by" if not direct else "Slack group direct message from"
                if event.get("channel_type") == "mpim" else "Slack direct message from")
        thread = event.get("thread_ts")
        about = f", thread {thread}" if thread and thread != event["ts"] else ""
        summary = f"{kind} {who}{where}: read it with slack_messages (conversation {conversation}{about})"
        with self.runtime.database.transaction() as uow:
            agent_id = access.bound_agent(self.runtime.paths, uow)
            if agent_id is None or self._known(uow, source_id):
                return None
            return emit_event(uow, project_id=None, source_type=SOURCE_TYPE, source_id=source_id, source_revision=1,
                              actor_id=None, event_type=EVENT_TYPE, summary=summary, required=[agent_id],
                              visibility={"conversation_id": conversation, "reason": reason})

    @staticmethod
    def _known(uow, source_id) -> bool:
        # The event row is the delivery record, so a redelivery after a restart writes nothing.
        return uow.connection.execute("SELECT 1 FROM inbox_events WHERE source_type=? AND source_id=? LIMIT 1",
                                      (SOURCE_TYPE, source_id)).fetchone() is not None
