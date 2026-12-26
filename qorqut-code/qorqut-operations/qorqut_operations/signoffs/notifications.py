"""Tells the owner in the app which cards wait. It wakes no agent and calls nothing outside.

A card whose alert is on is told once, and every hour while it is urgent or blocking. A daily summary lists the others whose alert is on
or that wait for long."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from zoneinfo import ZoneInfo

from qorqut_operations.contracts import canonical_hash, new_id, utc_text
from qorqut_operations.errors import require
from qorqut_operations.storage.repositories import decode_row
from .inputs import acknowledges, browser_action
from .ports import ABSENT

EASTERN = ZoneInfo("America/New_York")
SUMMARY_HOUR = 8
SUMMARY = f"the daily summary ({SUMMARY_HOUR:02d}:00 {EASTERN.key})"
WAITS_LONG = timedelta(days=1)
LONGEST_SNOOZE = timedelta(days=30)
OWNERS = ("SELECT p.id FROM principals p WHERE p.active=1 AND p.kind='human' "
          "AND EXISTS (SELECT 1 FROM installation i WHERE i.owner_principal_id=p.id)")
WAITING = "s.state='pending' AND s.superseded_by_id IS NULL"
# What the queue lists of a card.
LEAN = ("s.id,s.proposal_revision,s.payload_hash,s.category,s.review_project_id,s.created_at,"
        "json_extract(s.preview_json,'$.title') AS title,json_extract(s.preview_json,'$.input.kind') AS input_kind")


def instant(value):
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def snoozed(attention, now):
    until = attention.get("snoozed_until")
    return bool(until) and instant(until) > now


def presses(attention):
    return bool(attention["urgent"] or attention["blocking"])


def repeats(attention):
    return bool(attention["notify"]) and presses(attention)


def in_summary(card, now):
    """Not a card that is repeated by itself, and not one that is only to read."""
    attention = card["attention"]
    return (not repeats(attention) and not acknowledges(card["input"])
            and (bool(attention["notify"]) or instant(card["created_at"]) <= now - WAITS_LONG))


def _dismiss(uow, now, condition, *values):
    uow.connection.execute(f"UPDATE signoff_notifications SET dismissed_at=? WHERE dismissed_at IS NULL AND {condition}", (now, *values))


class SignoffNotifications:
    def __init__(self, service):
        self.service = service
        self.database = service.database

    def _now(self):
        return instant(self.service.clock())

    def _scopes(self, context, uow):
        """The caller, who has to be human, and the projects it owns, with Global last."""
        context = self.service.app.current_context(context, uow)
        require(context.principal_kind == "human", "Owner attention is available only to humans", "forbidden")
        installation = uow.repository("installation").get("service")
        if not installation or installation["owner_principal_id"] != context.principal_id:
            return context, []
        projects = [dict(row) for row in uow.connection.execute("SELECT id,name,slug FROM projects WHERE archived_at IS NULL")
                    if row["id"] in context.allowed_project_ids]
        return context, [*projects, {"id": None, "name": "Global", "slug": None}]

    def _pending(self, context, projects, uow, columns="s.*", *, managed=False):
        """The waiting cards that the caller may see with their projects. ``managed``: also what waits for the coordinator."""
        management = self.service.ports.management
        for project in projects:
            where, values = self.service._visibility(replace(context, project_id=project["id"], review_project_id=project["id"]), uow)
            if not managed and management is not ABSENT:
                where += f" AND NOT ({management.managed_input_sql})"
            for row in uow.connection.execute(f"SELECT {columns} FROM signoffs s WHERE {where} AND s.review_project_id IS ? AND {WAITING} "
                                              "ORDER BY s.created_at,s.id", [*values, project["id"]]):
                yield project, row

    def _cards(self, context, uow, *, managed=False):
        context, projects = self._scopes(context, uow)
        return context, projects, [
            {**self.service._dto(decode_row(row), uow, detail=False, ctx=context), "project_slug": project["slug"], "project_name": project["name"]}
            for project, row in self._pending(context, projects, uow, managed=managed)]

    def shows_live_tab(self, context, signoff_id, uow):
        """Whether the detail of the card shows a browser tab as it is now, which changes without any write to the store."""
        service = self.service
        row = service._row(service._context(context, uow), signoff_id, uow)
        return service.ports.tabs is not ABSENT and browser_action((row["preview_json"] or {}).get("input")) and service._waits(row)

    def queue_rows(self, context, uow):
        """The cards of ``overview`` with only what a queue lists, for a cheap and frequent read."""
        context, projects = self._scopes(context, uow)
        return [{**dict(row), "project_slug": project["slug"]} for project, row in self._pending(context, projects, uow, LEAN)]

    def overview(self, context, *, all_items=False):
        with self.database.read() as uow:
            context, projects, cards = self._cards(context, uow, managed=all_items)
            now, counts = utc_text(self._now()), []
            for project in projects:
                here = [card for card in cards if card["review_project_id"] == project["id"]]
                decisions = [card for card in here if not acknowledges(card["input"])]
                tasks = self.service.ports.tasks.open_assigned_count(uow, project["id"], context.principal_id, now)
                counts.append({**project, "signoffs": len(decisions), "tasks": tasks, "total": len(decisions) + tasks,
                               "urgent": sum(presses(card["attention"]) for card in decisions), "to_read": len(here) - len(decisions)})
            return {"projects": counts, "urgent": [card for card in cards if presses(card["attention"])]}

    def _deliver(self, owner, kind, cards, key, now, uow):
        """Replaces the earlier deliveries of the same cards, and a summary the earlier one, so that no backlog is left."""
        identities = json.dumps([card["id"] for card in cards])
        if kind == "summary":
            _dismiss(uow, now, "owner_id=? AND kind='summary'", owner)
        _dismiss(uow, now, "owner_id=? AND kind='individual' AND EXISTS(SELECT 1 FROM json_each(signoff_ids_json) told "
                 "WHERE told.value IN (SELECT value FROM json_each(?)))", owner, identities)
        uow.connection.execute(
            "INSERT OR IGNORE INTO signoff_notifications(id,owner_id,delivery_key,kind,signoff_ids_json,created_at) VALUES(?,?,?,?,?,?)",
            (new_id(), owner, key, kind, identities, now))

    def _may_be_due(self, now, today):
        """Spares most ticks a write. It asks less than the tick, so it can only be wrong by saying yes. ``today`` is None before the
        hour of the summary."""
        with self.database.read() as uow:
            try:
                if any(instant(row["next_notify_at"]) <= now and not snoozed(dict(row), now) for row in uow.connection.execute(
                        "SELECT a.next_notify_at,a.snoozed_until FROM signoff_attention a JOIN signoffs s ON s.id=a.signoff_id "
                        f"WHERE a.notify=1 AND a.next_notify_at IS NOT NULL AND {WAITING}")):
                    return True
            except (ValueError, TypeError, AttributeError):
                return True
            return today is not None and uow.connection.execute(
                f"SELECT 1 FROM ({OWNERS}) o LEFT JOIN signoff_notification_schedule d ON d.owner_id=o.id "
                "WHERE coalesce(d.last_summary_date,'')<? LIMIT 1", (today,)).fetchone() is not None

    def tick(self):
        now = self._now()
        local, at = now.astimezone(EASTERN), utc_text(now)
        today = local.date().isoformat() if local.hour >= SUMMARY_HOUR else None
        if not self._may_be_due(now, today):
            return
        # The name of the operation is how the host's change feed learns of a new delivery: these tables have no capture trigger.
        with self.database.transaction(operation="signoffs_notification_tick") as uow:
            app, execute, next_at = self.service.app, uow.connection.execute, {}
            app.ensure_writes_open(uow)
            for owner, in execute(OWNERS).fetchall():
                context, listed = app.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow), []
                for card in self._cards(context, uow)[2]:
                    attention = card["attention"]
                    if snoozed(attention, now):
                        continue
                    due = attention["next_notify_at"] if attention["notify"] else None
                    if due and instant(due) <= now:
                        self._deliver(owner, "individual", [card], canonical_hash({"owner": owner, "id": card["id"], "due": due}), at, uow)
                        next_at[card["id"]] = utc_text(now + timedelta(hours=1)) if repeats(attention) else None
                    elif in_summary(card, now):
                        listed.append(card)
                last = execute("SELECT last_summary_date FROM signoff_notification_schedule WHERE owner_id=?", (owner,)).fetchone()
                if today is None or last and last[0] >= today:
                    continue
                if listed:
                    self._deliver(owner, "summary", listed, canonical_hash({"owner": owner, "date": today}), at, uow)
                execute("INSERT INTO signoff_notification_schedule(owner_id,last_summary_date) VALUES(?,?) "
                        "ON CONFLICT(owner_id) DO UPDATE SET last_summary_date=excluded.last_summary_date", (owner, today))
            for identity, due in next_at.items():
                execute("UPDATE signoff_attention SET next_notify_at=?,updated_at=? WHERE signoff_id=?", (due, at, identity))

    def announced(self, card, uow):
        """What the owner is sent about the card and when, in words for the agent that has just set its alert."""
        attention, now, management = card["attention"], self._now(), self.service.ports.management
        if management is not ABSENT and uow.connection.execute(
                f"SELECT 1 FROM signoffs s WHERE s.id=? AND ({management.managed_input_sql})", (card["id"],)).fetchone():
            return "Nothing is sent to the owner: this question waits for the coordinator."
        if not attention["notify"]:
            return f"No message is sent. If the card still waits after a day, it is listed in {SUMMARY}."
        due = attention["next_notify_at"]
        if snoozed(attention, now):
            start = f"when the owner's snooze ends ({attention['snoozed_until']})"
        else:
            start = f"at {due}" if due and instant(due) > now else "within a minute"
        if repeats(attention):
            return f"A message goes to the owner {start}, then one every hour while the card waits."
        told = f"One message goes to the owner {start}." if due else "The owner has already had the message; it is not repeated."
        return told if acknowledges(card["input"]) else f"{told} While the card waits it is also listed in {SUMMARY}."

    def deliveries(self, context, *, all_items=False):
        with self.database.read() as uow:
            return self.deliveries_in(context, uow, all_items=all_items)

    def deliveries_in(self, context, uow, *, all_items=False):
        """What the owner has been told and not dismissed, with the cards that still belong to it."""
        context, _, cards = self._cards(context, uow, managed=all_items)
        now = self._now()
        awake = {card["id"]: card for card in cards if not snoozed(card["attention"], now)}
        belongs = {"individual": lambda card: card["attention"]["notify"], "summary": lambda card: in_summary(card, now)}
        found = []
        for row in uow.connection.execute("SELECT * FROM signoff_notifications WHERE owner_id=? AND dismissed_at IS NULL "
                                          "ORDER BY created_at,id", (context.principal_id,)):
            told = [awake[identity] for identity in json.loads(row["signoff_ids_json"]) if identity in awake]
            if items := [card for card in told if belongs[row["kind"]](card)]:
                found.append({"id": row["id"], "kind": row["kind"], "created_at": row["created_at"], "items": items})
        return {"items": found}

    def dismiss(self, context, identity):
        with self.database.transaction(operation="signoffs_notification_dismiss") as uow:
            context, _ = self._scopes(context, uow)
            self.service.app.ensure_writes_open(uow)
            require(uow.connection.execute("SELECT 1 FROM signoff_notifications WHERE id=? AND owner_id=?",
                                           (identity, context.principal_id)).fetchone(), "Notification does not exist", "not_found")
            _dismiss(uow, self.service.clock(), "id=?", identity)
        return {"dismissed": True}

    def snooze(self, context, identity, until):
        try:
            end = instant(until)
        except (ValueError, TypeError, AttributeError):
            end = None
        require(end and ("+" in until[10:] or until.endswith("Z")), "Snooze requires a timestamp with timezone")
        now, until = self._now(), utc_text(end)
        require(now < end <= now + LONGEST_SNOOZE, "Snooze must be in the next 30 days")
        with self.database.transaction(operation="signoffs_notification_snooze") as uow:
            context, _, cards = self._cards(context, uow)
            self.service.app.ensure_writes_open(uow)
            require(any(card["id"] == identity for card in cards), "Pending signoff does not exist", "not_found")
            # A card nobody set a notification for can wait too: its row starts with everything off, so nothing is sent for it.
            uow.connection.execute("INSERT OR IGNORE INTO signoff_attention(signoff_id,updated_at) VALUES(?,?)", (identity, utc_text(now)))
            uow.connection.execute("UPDATE signoff_attention SET snoozed_until=?,next_notify_at=?,updated_at=? WHERE signoff_id=?",
                                   (until, until, utc_text(now), identity))
            _dismiss(uow, utc_text(now), "owner_id=? AND kind='individual' AND EXISTS(SELECT 1 FROM json_each(signoff_ids_json) "
                     "WHERE value=?)", context.principal_id, identity)
        return {"signoff_id": identity, "snoozed_until": until}
