import base64
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
import json
import logging
import time

from qorqut_operations.application.plans import page_position, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, canonical_bytes, new_id, plain
from qorqut_operations.project_lifecycle import is_archived_project

from qorqut.agents.global_scope import active_global
from qorqut.agents.roles import SESSION_REFUSAL, WATCHER_REFUSAL, WATCHER_ROLE, is_session, is_watcher
from qorqut.management.identity import configured_ordubashy, installation_owner, is_active_installation_owner

from . import timing
from .firing import close_occurrence

LOG = logging.getLogger(__name__)

STATES = ("scheduled", "due", "paused", "dismissed", "cancelled")
ACTIVE = STATES[:3]
DEFAULT_PAGE, MAX_PAGE, SCAN_CHUNK, SCAN_LIMIT = 25, 100, 100, 500
PUBLISH_PER_RECIPIENT, PUBLISH_BATCH, PASS_SECONDS = 5, 25, 1.5
RETRY_BASE_SECONDS, RETRY_CAP_SECONDS = 30, 900
DUE_SORT = "COALESCE(CASE WHEN state='due' THEN due_at END, next_at, due_at, created_at)"
ACT = "schedules_message_snooze"  # what an agent recipient must still be allowed, when registered
AUTHORITY = "schedules_message_set"  # what the authorizing coordinator must still be allowed
NAME_LIMIT = 100
STALE = "Reminder changed; read it again and use the current revision"

# A reminder with its schedule; ``due`` is an open occurrence on a schedule that has not ended.
ROWS = (
    "SELECT r.*, s.status AS sched_status, s.paused_reason AS paused_reason, s.next_at AS next_at, s.last_slot AS last_slot, "
    "s.revision AS revision, s.updated_at AS updated_at, s.when_json AS when_text, "
    "CASE WHEN r.current_occurrence_id IS NOT NULL AND s.status!='ended' THEN 'due' "
    "WHEN s.status='ended' THEN CASE WHEN (SELECT o.close_reason FROM reminder_occurrences o WHERE o.reminder_id=r.id "
    "ORDER BY o.created_at DESC, o.id DESC LIMIT 1)='dismissed' THEN 'dismissed' ELSE 'cancelled' END "
    "WHEN s.status='paused' THEN 'paused' ELSE 'scheduled' END AS state "
    "FROM reminders r JOIN schedules s ON s.id=r.id")


@dataclass(frozen=True)
class Access:
    ctx: object
    kind: str  # owner | coordinator | agent

    @property
    def manager(self):
        return self.kind in ("owner", "coordinator")


@contextmanager
def savepoint(uow, name):
    run = uow.connection.execute
    run(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        run(f"ROLLBACK TO SAVEPOINT {name}")
        raise
    finally:
        run(f"RELEASE SAVEPOINT {name}")


def stored_link(row):
    value = row["linked_item_json"]
    if value is None:
        return None
    link = json.loads(value) if isinstance(value, str) else value
    return {"type": link["type"], "id": link["id"], "project_id": link.get("project_id")}


def _canonical(value):
    return canonical_bytes(value).decode("utf-8")


def _link_json(link):
    return None if link is None else json.dumps(link, sort_keys=True)


def _scope(project_id):
    return "project:" + project_id if project_id else "global"


def _active_kind(uow, principal_id):
    row = uow.connection.execute("SELECT kind,active FROM principals WHERE id=?", (principal_id,)).fetchone()
    return row["kind"] if row is not None and row["active"] else None


class ReminderService:
    def __init__(self, runtime):
        from .defaults import BrowserCleanupDefaults
        self.runtime, self.app = runtime, runtime.application
        self.clock = getattr(runtime.inbox, "clock", None) or utc_clock
        self.delivery, self.defaults = None, BrowserCleanupDefaults(self)

    def register(self):
        from .delivery import ReminderDelivery
        self.delivery = ReminderDelivery(self.runtime, self)
        self.app.reminders = self.runtime.reminders = self
        return self

    @staticmethod
    def namespace(ctx):
        return _scope(ctx.project_id)

    def caller(self, ctx, uow):
        ctx = self.app.current_context(ctx, uow)
        if ctx.principal_kind == "human":
            if is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind):
                return Access(ctx, "owner")
        elif ctx.principal_kind == "agent":
            return Access(ctx, "coordinator" if ctx.principal_id == configured_ordubashy(uow) else "agent")
        raise DomainError("forbidden", "Only the installation owner and registered agents manage reminders")

    def require_recipient(self, access, recipient_id):
        if not access.manager and recipient_id != access.ctx.principal_id:
            raise DomainError("forbidden", "Only the owner and Ordubashy may set reminders for another recipient")

    def refuse_watcher(self, uow, recipient_id):
        if is_watcher(uow.connection, recipient_id):
            raise DomainError("validation_error", WATCHER_REFUSAL)
        if is_session(uow.connection, recipient_id):
            raise DomainError("validation_error", SESSION_REFUSAL)

    def recipient_ok(self, uow, recipient_id, project_id, memo=None):
        memo = {} if memo is None else memo
        key = (recipient_id, project_id)
        if key not in memo:
            memo[key] = self._recipient_ok(uow, recipient_id, project_id)
        return memo[key]

    def _recipient_ok(self, uow, recipient_id, project_id):
        kind = _active_kind(uow, recipient_id)
        if kind == "human":
            return is_active_installation_owner(uow, recipient_id, "human")
        if kind != "agent":
            return False
        if project_id is None:
            return active_global(uow.connection, recipient_id) is not None
        ctx = self._context(uow, recipient_id, project_id)
        return ctx is not None and project_id in ctx.allowed_project_ids

    def permitted(self, uow, principal_id, project_id, operation):
        ctx = self._context(uow, principal_id, project_id)
        if ctx is None:
            return False
        try:
            decision = self.app.authorize(ctx, self.app.registry.get(operation), (), uow, namespace=_scope(project_id))
        except DomainError:
            return False
        return decision.mode == "allow"

    def authority_ok(self, uow, row):
        authority = row["authority_principal_id"]
        kind = _active_kind(uow, authority)
        if kind == "human":
            return is_active_installation_owner(uow, authority, "human")
        if kind != "agent":
            return False
        if authority == configured_ordubashy(uow):
            return self.permitted(uow, authority, row["project_id"], AUTHORITY)
        return authority == row["recipient_id"]

    def link_ok(self, uow, row):
        link = stored_link(row)
        return link is None or all(self._reads(uow, principal_id, link)
                                   for principal_id in sorted({row["authority_principal_id"], row["recipient_id"]}))

    def deliverable(self, uow, row):
        return (self.recipient_ok(uow, row["recipient_id"], row["project_id"]) and self.authority_ok(uow, row)
                and self.link_ok(uow, row))

    def reachable(self, access, row, uow, memo=None):
        if access.kind == "owner":
            return True
        if access.manager:
            return not is_archived_project(uow.connection, row["project_id"])
        return (row["recipient_id"] == access.ctx.principal_id
                and self.recipient_ok(uow, row["recipient_id"], row["project_id"], memo))

    def read_link(self, ctx, link, uow):
        focus = getattr(self.runtime, "focus", None)
        if focus is None:
            return None
        try:
            return focus.resolve(ctx, {key: link[key] for key in ("type", "id", "project_id")}, uow)
        except (DomainError, KeyError, TypeError, ValueError, LookupError):
            return None

    def _reads(self, uow, principal_id, link):
        ctx = self.principal_context(uow, principal_id)
        return ctx is not None and self.read_link(ctx, link, uow) is not None

    def check_link(self, access, recipient_id, link, uow):
        if self.read_link(access.ctx, link, uow) is None:
            raise DomainError("validation_error", "The linked item is unavailable to you")
        if recipient_id != access.ctx.principal_id and not self._reads(uow, recipient_id, link):
            raise DomainError("validation_error", "The linked item is unavailable to the recipient")

    def _context(self, uow, principal_id, project_id):
        try:
            return self.app.policy.context_for(principal_id, project_id=project_id, review_project_id=None, uow=uow)
        except DomainError:
            return None

    def principal_context(self, uow, principal_id):
        return self._context(uow, principal_id, None)

    def names(self, uow, rows, memo):
        for identity in {row[key] for row in rows for key in ("recipient_id", "creator_id")} - memo.keys():
            found = uow.connection.execute("SELECT display_name FROM principals WHERE id=?", (identity,)).fetchone()
            memo[identity] = found["display_name"] if found else None
        return memo

    def view(self, ctx, row, uow, memo):
        link, available = stored_link(row), True
        if link is not None:
            key = (ctx.principal_id, link["type"], link["id"], link["project_id"])
            if key not in memo["links"]:
                memo["links"][key] = self.read_link(ctx, link, uow)
            card = memo["links"][key]
            available = card is not None
            # A link this viewer cannot read now is not shown at all.
            link = {**link, "label": card.get("label")} if available else None
        names = self.names(uow, [row], memo["names"])
        due = row["state"] == "due"
        result = {
            "reminder_id": row["id"], "revision": row["revision"], "text": row["text"],
            "recipient_id": row["recipient_id"], "recipient_name": names.get(row["recipient_id"]),
            "creator_id": row["creator_id"], "creator_name": names.get(row["creator_id"]),
            "project_id": row["project_id"],
            "at": row["due_at"] if due else row["next_at"] or row["due_at"],
            "state": row["state"],
            "recurrence": {"schedule": row["schedule"], "timezone": row["timezone"]} if row["schedule"] else None,
            "time_critical": bool(row["time_critical"]), "linked_item": link, "link_available": available,
            "occurrence_id": row["current_occurrence_id"] if due else None,
            "due_at": row["due_at"] if due else None,
            "next_at": row["next_at"] if row["state"] in ("scheduled", "due") else None,
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }
        installation = uow.repository("installation").get("service")
        if (installation and row["recipient_id"] == installation["owner_principal_id"]
                and self.runtime.selection.owner_transport() is None):
            result["notification_delivery"] = {"state": "unavailable", "reason": "owner_transport_not_installed"}
        if row["state"] in ACTIVE and is_watcher(uow.connection, row["recipient_id"]):
            result["notification_delivery"] = {"state": "undelivered", "reason": WATCHER_REFUSAL}
        return result

    @staticmethod
    def memo():
        return {"names": {}, "links": {}, "recipients": {}}

    def decode(self, raw, now=None):
        """A joined row with ``when``, the cron ``schedule``/``timezone`` and, before the engine computed it, ``next_at``."""
        row = dict(raw)
        when = row["when"] = json.loads(row.pop("when_text"))
        cron = when.get("kind") == "cron"
        row["schedule"], row["timezone"] = (when["cron"], when["timezone"]) if cron else (None, None)
        if row["next_at"] is None and row["sched_status"] == "active":
            try:
                at = (timing.parse_at(when["at"]) if when["kind"] == "once"
                      else timing.first_slot_after(when["cron"], when["timezone"], now or self.clock()))
                row["next_at"] = timing.stamp(at)
            except DomainError:
                pass
        return row

    def load(self, uow, reminder_id):
        row = uow.connection.execute(f"SELECT * FROM ({ROWS}) WHERE id=?", (reminder_id,)).fetchone()
        return self.decode(row) if row else None

    def required(self, access, reminder_id, uow):
        row = self.load(uow, reminder_id)
        if row is None or not self.reachable(access, row, uow):
            raise DomainError("not_found", "No such reminder")
        return row

    @staticmethod
    def revision(row, expected):
        if expected is not None and row["revision"] != expected:
            raise DomainError("revision_conflict", STALE, current_revision=row["revision"])

    def get(self, ctx, args, options, uow):
        access = self.caller(ctx, uow)
        row = self.required(access, args["reminder_id"], uow)
        return {"reminder": self.view(access.ctx, row, uow, self.memo())}

    def list(self, ctx, args, options, uow):
        access = self.caller(ctx, uow)
        ctx = access.ctx
        everyone = bool(args.get("all_recipients"))
        if everyone and args.get("recipient_id"):
            raise DomainError("validation_error", "Choose a recipient_id or all_recipients, not both")
        recipient = args.get("recipient_id") or ctx.principal_id
        if (everyone or recipient != ctx.principal_id) and not access.manager:
            raise DomainError("forbidden", "Agents may list only their own reminders")
        values = list(args.get("states") or ("scheduled", "due"))
        where = ["state IN (" + ",".join("?" for _ in values) + ")"]
        if not everyone:
            where.append("recipient_id=?")
            values.append(recipient)
        if not args.get("all_scopes"):
            where.append("project_id IS ?")
            values.append(ctx.project_id)
        binding, after = page_position(args, self.namespace(ctx) + "/" + ctx.principal_id, "reminders_list")
        memo = self.memo()
        items, cursor = self.scan(uow, " AND ".join(where), values, DUE_SORT, False, binding, after,
                                  args.get("limit", DEFAULT_PAGE),
                                  lambda row: self.reachable(access, row, uow, memo["recipients"]))
        return {"reminders": [self.view(ctx, row, uow, memo) for row in items], "next_cursor": cursor}

    def due_for_queue(self, ctx, uow):
        """``list`` of the caller's due reminders in all scopes, all pages, without resolving links or names."""
        access = self.caller(ctx, uow)
        ctx = access.ctx
        scope = self.namespace(ctx) + "/" + ctx.principal_id
        recipients = self.memo()["recipients"]
        args, found = {"states": ["due"], "all_scopes": True, "limit": MAX_PAGE}, []
        while True:
            binding, after = page_position(args, scope, "reminders_list")
            items, cursor = self.scan(uow, "state IN (?) AND recipient_id=?", ["due", ctx.principal_id], DUE_SORT, False,
                                      binding, after, MAX_PAGE,
                                      lambda row: self.reachable(access, row, uow, recipients))
            found.extend({"reminder_id": row["id"], "occurrence_id": row["current_occurrence_id"],
                          "revision": row["revision"], "text": row["text"], "updated_at": row["updated_at"]}
                         for row in items)
            if cursor is None:
                return found
            args = {**args, "cursor": cursor}

    def scan(self, uow, where, values, key, descending, binding, after, want, accept):
        """``(rows, cursor)``: a keyset page that examines at most SCAN_LIMIT rows, whatever ``accept`` drops."""
        if after is not None and (len(after) != 2 or any(not isinstance(item, str) for item in after)):
            raise DomainError("validation_error", "Invalid or differently scoped reminder cursor")
        order, comparison = ("DESC", "<") if descending else ("ASC", ">")
        found, scanned, exhausted, last = [], 0, False, after
        while len(found) <= want and scanned < SCAN_LIMIT:
            clause, parameters = where, list(values)
            if last is not None:
                clause += f" AND ({key} {comparison} ? OR ({key} = ? AND id {comparison} ?))"
                parameters += [last[0], last[0], last[1]]
            rows = uow.connection.execute(
                f"SELECT *, {key} AS sort_at FROM ({ROWS}) WHERE {clause} ORDER BY {key} {order}, id {order} LIMIT ?",
                [*parameters, SCAN_CHUNK]).fetchall()
            for row in rows:
                scanned += 1
                last = [row["sort_at"], row["id"]]
                decoded = self.decode(row)
                if accept(decoded):
                    found.append(decoded)
                if len(found) > want:
                    break
            if len(rows) < SCAN_CHUNK and len(found) <= want:
                exhausted = True
                break
        page = found[:want]
        if len(found) > want:
            last = [page[-1]["sort_at"], page[-1]["id"]]
        elif exhausted:
            last = None
        if last is None:
            return page, None
        return page, base64.urlsafe_b64encode(canonical_bytes({"binding": binding, "after": last})).decode("ascii")

    def target(self, uow, recipient_id):
        return "owner" if recipient_id == installation_owner(uow) else "agent"

    @staticmethod
    def clean_text(value):
        text = value.strip()
        if not 1 <= len(text) <= 240:
            raise DomainError("validation_error", "Reminder text must be 1 to 240 characters")
        return text

    @staticmethod
    def future(value, now, label="Reminder time"):
        when = timing.parse_at(value, label)
        if when <= now:
            raise DomainError("validation_error", "Choose a time in the future")
        return when

    def normalize_when(self, when, now):
        if not isinstance(when, dict):
            raise DomainError("validation_error", "Give when: once at a time, or cron with a timezone")
        if when.get("kind") == "once":
            return {"kind": "once", "at": timing.stamp(self.future(when.get("at") or "", now)), "timezone": "UTC"}
        if when.get("kind") == "cron":
            cron, name = timing.normalize_recurrence({"schedule": when.get("cron"), "timezone": when.get("timezone")})
            timing.first_slot_after(cron, name, now)
            return {"kind": "cron", "cron": cron, "timezone": name}
        raise DomainError("validation_error", "A reminder is once at a time, or cron with a timezone")

    def _addressee(self, access, recipient, project_id, uow):
        self.require_recipient(access, recipient)
        self.refuse_watcher(uow, recipient)
        if not self.recipient_ok(uow, recipient, project_id):
            raise DomainError("validation_error", "That recipient cannot receive reminders in this scope")

    def create(self, uow, ctx, payload, when, now=None):
        """``payload``: ``text`` and optionally ``recipient_id`` (default: caller), ``time_critical``, ``linked_item``, ``id``."""
        uow.require_write()
        access = self.caller(ctx, uow)
        ctx, now = access.ctx, self.clock() if now is None else now
        recipient = payload.get("recipient_id") or ctx.principal_id
        self._addressee(access, recipient, ctx.project_id, uow)
        text = self.clean_text(payload["text"])
        when = self.normalize_when(when, now)
        link = payload.get("linked_item")
        if link is not None:
            self.check_link(access, recipient, link, uow)
        identity = payload.get("id") or new_id()
        if uow.connection.execute("SELECT 1 FROM schedules WHERE id=? UNION SELECT 1 FROM reminders WHERE id=?",
                                  (identity, identity)).fetchone():
            raise DomainError("conflict", "A reminder with that id already exists")
        stamp = timing.stamp(now)
        uow.connection.execute(
            "INSERT INTO reminders(id,project_id,creator_id,authority_principal_id,recipient_id,text,linked_item_json,time_critical,"
            "generation,due_at,current_occurrence_id,defer_until,created_at) VALUES(?,?,?,?,?,?,?,?,1,NULL,NULL,NULL,?)",
            (identity, ctx.project_id, ctx.principal_id, ctx.principal_id, recipient, text, _link_json(link),
             int(bool(payload.get("time_critical"))), stamp))
        uow.connection.execute(
            "INSERT INTO schedules(id,revision,scope,project_id,name,created_by,created_at,updated_by,updated_at,when_json,"
            "occurrence_count,next_at,last_slot,action_kind,action_ref_json,status,paused_reason,paused_by,approval_json,legacy_ref) "
            "VALUES(?,1,?,?,?,?,?,?,?,?,0,NULL,NULL,'message',?,'active',NULL,NULL,NULL,NULL)",
            (identity, "project" if ctx.project_id else "global", ctx.project_id, text[:NAME_LIMIT], ctx.principal_id, stamp,
             ctx.principal_id, stamp, _canonical(when),
             _canonical({"reminder_id": identity, "target": self.target(uow, recipient)})))
        return identity

    def schedule_update(self, uow, row, changes, actor, now):
        changes = {**changes, "revision": row["revision"] + 1, "updated_at": timing.stamp(now), "updated_by": actor}
        for key in ("when_json", "action_ref_json"):
            if key in changes:
                changes[key] = _canonical(changes[key])
        cursor = uow.connection.execute(
            "UPDATE schedules SET " + ",".join(f"{key}=?" for key in changes) + " WHERE id=? AND revision=?",
            [*changes.values(), row["id"], row["revision"]])
        if cursor.rowcount != 1:
            raise DomainError("revision_conflict", STALE)

    @staticmethod
    def payload_update(uow, reminder_id, changes):
        if changes:
            uow.connection.execute("UPDATE reminders SET " + ",".join(f"{key}=?" for key in changes) + " WHERE id=?",
                                   [*changes.values(), reminder_id])

    def _for_write(self, uow, ctx, reminder_id):
        uow.require_write()
        access = self.caller(ctx, uow)
        return access, self.required(access, reminder_id, uow)

    def edit(self, uow, ctx, reminder_id, payload, when, expected_revision):
        """``payload`` holds only the fields to change; ``when=None`` keeps the time."""
        access, row = self._for_write(uow, ctx, reminder_id)
        self.revision(row, expected_revision)
        if row["sched_status"] == "ended":
            raise DomainError("invalid_transition", "Only an active reminder can be changed")
        now = self.clock()
        changes, schedule, close = {}, {}, None
        if "text" in payload:
            changes["text"] = self.clean_text(payload["text"])
        if "time_critical" in payload:
            changes["time_critical"] = int(bool(payload["time_critical"]))
        recipient = payload.get("recipient_id", row["recipient_id"])
        moved = recipient != row["recipient_id"]
        if moved:
            self._addressee(access, recipient, row["project_id"], uow)
            changes["recipient_id"] = recipient
        link = payload["linked_item"] if "linked_item" in payload else stored_link(row)
        if link is not None and ("linked_item" in payload or moved):
            self.check_link(access, recipient, link, uow)
        if "linked_item" in payload:
            changes["linked_item_json"] = _link_json(link)
        retime = False
        if when is not None:
            # An unchanged one-off time is kept even once it is past.
            same_once = (when.get("kind") == "once" and row["when"].get("kind") == "once" and isinstance(when.get("at"), str)
                         and timing.parse_at(when["at"]) == timing.parse_at(row["when"]["at"]))
            wanted = row["when"] if same_once else self.normalize_when(when, now)
            if wanted != row["when"]:
                retime = True
                schedule.update(when_json=wanted, next_at=None, last_slot=None, status="active", paused_reason=None,
                                paused_by=None)
        if retime or moved:
            changes["authority_principal_id"] = access.ctx.principal_id
            changes["generation"] = row["generation"] + 1
        if retime:
            changes["current_occurrence_id"] = None
            close = "rescheduled"
        elif moved and row["state"] == "due":
            changes["current_occurrence_id"] = None
            close = "recipient_changed"
            schedule.update(self.fire_now(row, now))
        if "text" in changes:
            schedule["name"] = changes["text"][:NAME_LIMIT]
        if moved:
            schedule["action_ref_json"] = {"reminder_id": row["id"], "target": self.target(uow, recipient)}
        if not schedule and all(row.get(key) == value for key, value in changes.items()):
            return reminder_id
        if close and row["current_occurrence_id"]:
            close_occurrence(uow.connection, row["current_occurrence_id"], close, timing.stamp(now))
        self.payload_update(uow, row["id"], changes)
        self.schedule_update(uow, row, schedule, access.ctx.principal_id, now)
        return reminder_id

    @staticmethod
    def fire_now(row, now):
        stamp = timing.stamp(now)
        changes = {"next_at": stamp, "last_slot": None, "status": "active", "paused_reason": None, "paused_by": None}
        if row["when"].get("kind") == "once":
            changes["when_json"] = {**row["when"], "at": stamp}
        return changes

    def snooze(self, uow, ctx, reminder_id, until, *, occurrence_id=None):
        access, row = self._for_write(uow, ctx, reminder_id)
        if row["sched_status"] == "ended":
            raise DomainError("invalid_transition", "Only an active reminder can be snoozed")
        if occurrence_id is not None and row["current_occurrence_id"] != occurrence_id:
            raise DomainError("invalid_transition", "That reminder occurrence is no longer current; refresh before snoozing")
        now = self.clock()
        until = self.future(until, now, "Snooze time")
        if row["current_occurrence_id"]:
            close_occurrence(uow.connection, row["current_occurrence_id"], "snoozed", timing.stamp(now))
        self.payload_update(uow, row["id"], {"current_occurrence_id": None, "generation": row["generation"] + 1,
                                             "defer_until": None, "authority_principal_id": access.ctx.principal_id})
        self.schedule_update(uow, row, self.fire_now(row, until), access.ctx.principal_id, now)
        return reminder_id

    def dismiss(self, uow, ctx, reminder_id, *, occurrence_id=None):
        access, row = self._for_write(uow, ctx, reminder_id)
        if row["state"] != "due" or (occurrence_id is not None and row["current_occurrence_id"] != occurrence_id):
            raise DomainError("invalid_transition", "That reminder occurrence is no longer current; refresh before dismissing")
        now = self.clock()
        close_occurrence(uow.connection, row["current_occurrence_id"], "dismissed", timing.stamp(now))
        self.payload_update(uow, row["id"], {"current_occurrence_id": None})
        changes = {"status": "ended", "next_at": None} if row["when"].get("kind") == "once" else {}
        self.schedule_update(uow, row, changes, access.ctx.principal_id, now)
        return reminder_id

    def cancel(self, uow, ctx, reminder_id):
        access, row = self._for_write(uow, ctx, reminder_id)
        self.cancel_row(uow, row, access.ctx.principal_id, self.clock())
        return reminder_id

    def cancel_row(self, uow, row, actor, now):
        if row["sched_status"] == "ended":
            raise DomainError("invalid_transition", "This reminder is already finished")
        if row["current_occurrence_id"]:
            close_occurrence(uow.connection, row["current_occurrence_id"], "cancelled", timing.stamp(now))
        self.payload_update(uow, row["id"], {"current_occurrence_id": None, "defer_until": None})
        self.schedule_update(uow, row, {"status": "ended", "next_at": None}, actor, now)

    def release_task(self, uow, project_id, task_id):
        """Cancel agents' live reminders to agents about a closed Task (a person's are kept); returns how many."""
        rows = uow.connection.execute(
            "SELECT r.id FROM reminders r JOIN schedules s ON s.id=r.id JOIN principals c ON c.id=r.creator_id "
            "JOIN principals t ON t.id=r.recipient_id "
            "WHERE s.status!='ended' AND c.kind='agent' AND t.kind='agent' "
            "AND json_extract(r.linked_item_json,'$.type')='task' AND json_extract(r.linked_item_json,'$.id')=? "
            "AND json_extract(r.linked_item_json,'$.project_id') IS ? ORDER BY r.id", (task_id, project_id)).fetchall()
        now = self.clock()
        for found in rows:
            self.cancel_row(uow, self.load(uow, found["id"]), None, now)
        return len(rows)

    def payload(self, row, occurrence):
        return {"reminder_id": row["id"], "occurrence_id": occurrence["id"], "revision": row["revision"],
                "recipient_id": row["recipient_id"], "creator_id": row["creator_id"], "project_id": row["project_id"],
                "text": row["text"], "due_at": occurrence["due_at"], "linked_item": stored_link(row),
                "time_critical": bool(row["time_critical"]), "recurring": row["schedule"] is not None}

    def current_occurrence(self, uow, occurrence_id):
        """The payload while the occurrence is current and deliverable, else None. Not a public authorization."""
        occurrence = uow.connection.execute("SELECT * FROM reminder_occurrences WHERE id=?", (occurrence_id,)).fetchone()
        if occurrence is None or occurrence["close_reason"] is not None:
            return None
        row = self.load(uow, occurrence["reminder_id"])
        if (row is None or row["state"] != "due" or row["current_occurrence_id"] != occurrence_id
                or row["recipient_id"] != occurrence["recipient_id"] or not self.deliverable(uow, row)):
            return None
        return self.payload(row, occurrence)

    def visible_occurrence(self, ctx, uow, occurrence_id):
        payload = self.current_occurrence(uow, occurrence_id)
        if payload is None or ctx.principal_id != payload["recipient_id"]:
            return None
        try:
            ctx = self.app.current_context(ctx, uow)
            project = None if ctx.principal_kind == "human" else payload["project_id"]
            selected = self.app.current_context(replace(ctx, project_id=project, review_project_id=project), uow)
            decision = self.act_decision(selected, uow, _scope(project))
        except DomainError:
            return None
        if decision is not None and decision.mode != "allow":
            return None
        link = payload["linked_item"]
        if link is not None and self.read_link(ctx, link, uow) is None:
            return None
        return {**payload, "link_available": True}

    def act_decision(self, ctx, uow, namespace):
        try:
            descriptor = self.app.registry.get(ACT)
        except (DomainError, KeyError, LookupError):
            return None
        return self.app.authorize(ctx, descriptor, (), uow, namespace=namespace)

    def reconcile(self, uow):
        stamp = timestamp(self.clock)
        published = self.publish_pending(uow, stamp, time.monotonic()) if self.delivery is not None else 0
        self.defaults.reconcile(uow)
        return {"published": published}

    def publish_pending(self, uow, stamp, started):
        pending = [row["id"] for row in uow.connection.execute(
            "SELECT id FROM (SELECT o.id AS id, o.created_at AS created_at, ROW_NUMBER() OVER (PARTITION BY o.recipient_id "
            "ORDER BY COALESCE(o.retry_at, o.created_at), o.id) AS rn FROM reminder_occurrences o "
            "WHERE o.receipt_json IS NULL AND o.close_reason IS NULL AND (o.retry_at IS NULL OR o.retry_at <= ?) "
            "AND o.recipient_id NOT IN (SELECT agent_id FROM agent_profiles WHERE json_extract(profile_json,'$.role.id')=?)) "
            "WHERE rn <= ? ORDER BY rn, created_at, id LIMIT ?",
            (stamp, WATCHER_ROLE, PUBLISH_PER_RECIPIENT, PUBLISH_BATCH))]
        published = 0
        for occurrence_id in pending:
            if time.monotonic() - started > PASS_SECONDS:
                break
            receipt = None
            try:
                with savepoint(uow, "reminder_publish"):
                    payload = self.current_occurrence(uow, occurrence_id)
                    receipt = self.delivery.publish(uow, payload) if payload is not None else None
                    if receipt is not None:
                        self.record_receipt(uow, occurrence_id, receipt, stamp)
            except DomainError as error:
                if error.code in {"authority_invalid", "maintenance"}:
                    raise
                LOG.warning("Reminder delivery deferred for %s: %s", occurrence_id, error.code)
                receipt = None
            except Exception:
                LOG.warning("Reminder delivery deferred for %s", occurrence_id, exc_info=True)
                receipt = None
            if receipt is not None:
                published += 1
                continue
            attempts = uow.connection.execute("SELECT attempts FROM reminder_occurrences WHERE id=?",
                                              (occurrence_id,)).fetchone()["attempts"]
            wait = timedelta(seconds=min(RETRY_CAP_SECONDS, RETRY_BASE_SECONDS * 2 ** min(attempts, 6)))
            uow.connection.execute("UPDATE reminder_occurrences SET attempts=attempts+1, retry_at=? WHERE id=?",
                                   (timing.stamp(timing.parse_stamp(stamp) + wait), occurrence_id))
        return published

    def record_receipt(self, uow, occurrence_id, receipt, stamp):
        # Every declared transport counts, ready or not.
        if not isinstance(receipt, dict) or receipt.get("kind") not in {"inbox", *(
                extension.id for extension in self.runtime.selection.extensions
                if extension.owner_notifications() is not None)}:
            raise DomainError("invalid_receipt", "Reminder delivery returned an unrecognized receipt")
        uow.connection.execute("UPDATE reminder_occurrences SET receipt_json=?, published_at=?, retry_at=NULL "
                               "WHERE id=? AND receipt_json IS NULL",
                               (json.dumps(plain(receipt), sort_keys=True), stamp, occurrence_id))
