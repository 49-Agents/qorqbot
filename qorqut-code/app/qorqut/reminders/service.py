"""The shared host reminder service: the payload, authority and delivery side of reminders.

A reminder is a ``message`` schedule (the engine owns WHEN and STATUS: ``schedules.when_json``, ``next_at``, ``status``) plus a
payload row in ``reminders`` with the SAME id (recipient, text, optional link, urgency, the one current due occurrence). Each due
moment is an immutable occurrence row that earns at most one durable delivery receipt. The engine's message handler claims a due
slot (``reminders.firing.claim``: it makes the occurrence); the reminder pass (``reconcile``, about every 3 seconds in the inbox
reconcile hook) only PUBLISHES pending occurrences through ``ReminderDelivery``, which writes the existing inbox event or the
selected connector receipt in the same transaction. Nothing here selects due reminders and the service never sends anything itself.

The plain service functions the tools call, each inside the caller's write unit: ``create``, ``edit``, ``snooze``, ``dismiss``,
``cancel``; the reads ``get``, ``list`` and ``due_for_queue``.

Authority: the installation owner and the configured Ordubashy manage every reminder; any other agent manages only the
reminders addressed to itself. ``creator_id`` stays the origin; ``authority_principal_id`` is whoever last authorized the
schedule, recipient or a snooze, and is the principal delivery rechecks. Recipient, scheduling authority and the linked item's
readability for both are rechecked when a delivery is published, when a queued owner delivery is admitted and when an inbox event
is read; delegated identities never manage reminders. A session is never a recipient."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
import base64
import json
import logging
import time

from qorqut_operations.application.plans import page_position, timestamp, utc_clock
from qorqut_operations.project_lifecycle import is_archived_project
from qorqut_operations.contracts import DomainError, canonical_bytes, new_id, plain
from qorqut.agents.global_scope import active_global
from qorqut.agents.roles import SESSION_REFUSAL, WATCHER_REFUSAL, WATCHER_ROLE, is_session, is_watcher
from qorqut.management.identity import configured_ordubashy, installation_owner, is_active_installation_owner

from . import timing
from .firing import close_occurrence
from .views import record, stored_link

LOG = logging.getLogger(__name__)

STATES = ("scheduled", "due", "paused", "dismissed", "cancelled")
ACTIVE = ("scheduled", "due", "paused")
DEFAULT_PAGE, MAX_PAGE, SCAN_CHUNK, SCAN_LIMIT = 25, 100, 100, 500
# One reminder pass publishes a bounded number of occurrences: per recipient, in all, and in wall time.
PUBLISH_PER_RECIPIENT, PUBLISH_BATCH, PASS_SECONDS = 5, 25, 1.5
RETRY_BASE_SECONDS, RETRY_CAP_SECONDS = 30, 900
DUE_SORT = "COALESCE(CASE WHEN state='due' THEN due_at END, next_at, due_at, created_at)"
# The operation an agent recipient must still be allowed (when it exists) to be handed its own due notice, and the one the
# scheduling authority of an agent-made reminder must still pass: the reminder tools of the ``schedules_*`` family.
ACT = "schedules_message_snooze"
AUTHORITY = "schedules_message_set"
NAME_LIMIT = 100

# The reminder as callers see it: payload row + its schedule. ``state`` is derived: due = an open occurrence on a schedule
# that is not ended; an ended schedule is dismissed when its last occurrence closed that way, else cancelled.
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
    """The refreshed caller and what it may manage."""
    ctx: object
    kind: str  # owner | coordinator | agent

    @property
    def manager(self):
        return self.kind in ("owner", "coordinator")


@contextmanager
def savepoint(uow, name):
    uow.connection.execute(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        uow.connection.execute(f"ROLLBACK TO SAVEPOINT {name}")
        uow.connection.execute(f"RELEASE SAVEPOINT {name}")
        raise
    uow.connection.execute(f"RELEASE SAVEPOINT {name}")


def when_text(value):
    return canonical_bytes(value).decode("utf-8")


class ReminderService:
    def __init__(self, runtime):
        self.runtime, self.app = runtime, runtime.application
        self.clock = getattr(runtime.inbox, "clock", None) or utc_clock
        self.delivery = None
        from .defaults import BrowserCleanupDefaults
        self.defaults = BrowserCleanupDefaults(self)

    def register(self):
        """No tools live here any more (``schedules_*`` carry them): this only wires delivery and the runtime handles."""
        from .delivery import ReminderDelivery
        self.delivery = ReminderDelivery(self.runtime, self)
        self.app.reminders = self
        self.runtime.reminders = self
        return self

    # ----- identity and authority ----------------------------------------------------------------------------------

    @staticmethod
    def namespace(ctx):
        return "project:" + ctx.project_id if ctx.project_id else "global"

    def caller(self, ctx, uow):
        ctx = self.app.current_context(ctx, uow)
        if ctx.principal_kind == "human":
            if not is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind):
                raise DomainError("forbidden", "Only the installation owner and registered agents manage reminders")
            return Access(ctx, "owner")
        if ctx.principal_kind != "agent":
            raise DomainError("forbidden", "Only the installation owner and registered agents manage reminders")
        return Access(ctx, "coordinator" if ctx.principal_id == configured_ordubashy(uow) else "agent")

    def require_recipient(self, access, recipient_id):
        if not access.manager and recipient_id != access.ctx.principal_id:
            raise DomainError("forbidden", "Only the owner and Ordubashy may set reminders for another recipient")

    def refuse_watcher(self, uow, recipient_id):
        if is_watcher(uow.connection, recipient_id):
            raise DomainError("validation_error", WATCHER_REFUSAL)
        if is_session(uow.connection, recipient_id):
            raise DomainError("validation_error", SESSION_REFUSAL)

    def recipient_ok(self, uow, recipient_id, project_id, memo=None):
        """The recipient is the active owner, or an active agent that can act in the reminder's scope."""
        key = (recipient_id, project_id)
        if memo is not None and key in memo:
            return memo[key]
        found = self._recipient_ok(uow, recipient_id, project_id)
        if memo is not None:
            memo[key] = found
        return found

    def _recipient_ok(self, uow, recipient_id, project_id):
        principal = uow.connection.execute("SELECT kind,active FROM principals WHERE id=?", (recipient_id,)).fetchone()
        if principal is None or not principal["active"]:
            return False
        if principal["kind"] == "human":
            return is_active_installation_owner(uow, recipient_id, "human")
        if principal["kind"] != "agent":
            return False
        if project_id is None:
            return active_global(uow.connection, recipient_id) is not None
        try:
            ctx = self.app.policy.context_for(recipient_id, project_id=project_id, review_project_id=None, uow=uow)
        except DomainError:
            return False
        return project_id in ctx.allowed_project_ids

    def permitted(self, uow, principal_id, project_id, operation):
        """Whether ``principal_id`` may *currently* run ``operation`` in the scope: an explicit deny stays effective."""
        try:
            ctx = self.app.policy.context_for(principal_id, project_id=project_id, review_project_id=None, uow=uow)
            decision = self.app.authorize(ctx, self.app.registry.get(operation), (), uow,
                                          namespace="project:" + project_id if project_id else "global")
        except DomainError:
            return False
        return decision.mode == "allow"

    def authority_ok(self, uow, row):
        """The principal that last authorized the schedule or recipient may still do so: the owner, Ordubashy (while it may still
        set message schedules), or an agent for its own reminder. ``creator_id`` is origin only and grants nothing over a new
        recipient."""
        authority = row["authority_principal_id"]
        principal = uow.connection.execute("SELECT kind,active FROM principals WHERE id=?", (authority,)).fetchone()
        if principal is None or not principal["active"]:
            return False
        if principal["kind"] == "human":
            return is_active_installation_owner(uow, authority, "human")
        if principal["kind"] != "agent":
            return False
        if authority == configured_ordubashy(uow):
            return self.permitted(uow, authority, row["project_id"], AUTHORITY)
        # An agent reminds only itself (its own reminder from before the move, or a snooze it set).
        return authority == row["recipient_id"]

    def link_ok(self, uow, row):
        """The saved linked item, when there is one, is readable *now* by the authorizing principal and the recipient."""
        link = stored_link(row)
        if link is None:
            return True
        for principal_id in sorted({row["authority_principal_id"], row["recipient_id"]}):
            ctx = self.principal_context(uow, principal_id)
            if ctx is None or self.read_link(ctx, link, uow) is None:
                return False
        return True

    def deliverable(self, uow, row):
        """The one shared delivery-eligibility rule; delivery and connector admission only consult it through the occurrence."""
        return (self.recipient_ok(uow, row["recipient_id"], row["project_id"]) and self.authority_ok(uow, row)
                and self.link_ok(uow, row))

    def reachable(self, access, row, uow, memo=None):
        """The owner reaches every reminder. The coordinator reaches every reminder outside archived projects, which are not
        current work; any other agent only its own, while it can still act in that scope."""
        if access.kind == "owner":
            return True
        if access.manager:
            return not is_archived_project(uow.connection, row["project_id"])
        return (row["recipient_id"] == access.ctx.principal_id
                and self.recipient_ok(uow, row["recipient_id"], row["project_id"], memo))

    # ----- linked items and views ------------------------------------------------------------------------------------

    def read_link(self, ctx, link, uow):
        """The Focus card of a reference as ``ctx`` may read it, or None. The existing item resolver decides readability."""
        focus = getattr(self.runtime, "focus", None)
        if focus is None:
            return None
        try:
            return focus.resolve(ctx, {"type": link["type"], "id": link["id"], "project_id": link["project_id"]}, uow)
        except (DomainError, KeyError, TypeError, ValueError, LookupError):
            return None

    def check_link(self, access, recipient_id, link, uow):
        """Both the creator and the recipient must be able to read the linked item."""
        if self.read_link(access.ctx, link, uow) is None:
            raise DomainError("validation_error", "The linked item is unavailable to you")
        if recipient_id != access.ctx.principal_id:
            peer = self.principal_context(uow, recipient_id)
            if peer is None or self.read_link(peer, link, uow) is None:
                raise DomainError("validation_error", "The linked item is unavailable to the recipient")

    def principal_context(self, uow, principal_id):
        """The principal's current invocation context from stored authority, or None when it cannot act."""
        try:
            return self.app.policy.context_for(principal_id, project_id=None, review_project_id=None, uow=uow)
        except DomainError:
            return None

    def names(self, uow, rows, memo):
        wanted = {identity for row in rows for identity in (row["recipient_id"], row["creator_id"]) if identity not in memo}
        for identity in wanted:
            found = uow.connection.execute("SELECT display_name FROM principals WHERE id=?", (identity,)).fetchone()
            memo[identity] = found["display_name"] if found else None
        return memo

    def view(self, ctx, row, uow, memo):
        """The caller's view; the linked reference and label appear only while this caller can read the item right now."""
        link, available = stored_link(row), True
        if link is not None:
            key = (ctx.principal_id, link["type"], link["id"], link["project_id"])
            if key not in memo["links"]:
                memo["links"][key] = self.read_link(ctx, link, uow)
            card = memo["links"][key]
            available = card is not None
            # A reference this viewer cannot read now is not shown at all, only flagged unavailable.
            link = {**link, "label": card.get("label")} if card is not None else None
        result = record(row, names=self.names(uow, [row], memo["names"]), link=link, link_available=available)
        installation = uow.repository("installation").get("service")
        # A transport counts only while its extension is ready, so an owner reminder of an extension that is not set
        # up is marked exactly as one of an installation without it: pending and visible.
        if (installation and row["recipient_id"] == installation["owner_principal_id"]
                and self.runtime.selection.owner_transport() is None):
            result["notification_delivery"] = {"state": "unavailable", "reason": "owner_transport_not_installed"}
        # A reminder set for the Watcher before this was refused stays as it is and says that it is never delivered.
        if row["state"] in ACTIVE and is_watcher(uow.connection, row["recipient_id"]):
            result["notification_delivery"] = {"state": "undelivered", "reason": WATCHER_REFUSAL}
        return result

    @staticmethod
    def memo():
        return {"names": {}, "links": {}, "recipients": {}}

    def decode(self, raw, now=None):
        """A joined row as a plain dict with the derived time fields: ``schedule``/``timezone`` (cron only), ``when`` and, while the
        engine has not yet computed the first slot of a new or changed schedule, the ``next_at`` it will compute."""
        row = dict(raw)
        when = json.loads(row.pop("when_text"))
        row["when"] = when
        row["schedule"], row["timezone"] = (when["cron"], when["timezone"]) if when.get("kind") == "cron" else (None, None)
        if row["next_at"] is None and row["sched_status"] == "active":
            try:
                if when["kind"] == "once":
                    row["next_at"] = timing.stamp(timing.parse_at(when["at"]))
                else:
                    row["next_at"] = timing.stamp(timing.first_slot_after(when["cron"], when["timezone"], now or self.clock()))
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
            raise DomainError("revision_conflict", "Reminder changed; read it again and use the current revision",
                              current_revision=row["revision"])

    # ----- reads -----------------------------------------------------------------------------------------------------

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
        states = list(args.get("states") or ("scheduled", "due"))
        where, values = ["state IN (" + ",".join("?" for _ in states) + ")"], list(states)
        if not everyone:
            where.append("recipient_id=?")
            values.append(recipient)
        if not args.get("all_scopes"):
            where.append("project_id IS ?")
            values.append(ctx.project_id)
        binding, after = page_position(args, self.namespace(ctx) + "/" + ctx.principal_id, "reminders_list")
        memo = self.memo()
        items, cursor = self.scan(uow, " AND ".join(where), values, DUE_SORT, False, binding, after, args.get("limit", DEFAULT_PAGE),
                                  lambda row: self.reachable(access, row, uow, memo["recipients"]))
        return {"reminders": [self.view(ctx, row, uow, memo) for row in items], "next_cursor": cursor}

    def due_for_queue(self, ctx, uow):
        """The caller's due reminders, in every scope, as the owner's attention queue lists them: the same caller and permission
        checks, the same due selection and the same order and paging as ``list`` with the states ``["due"]`` and all scopes, but
        only ``reminder_id``, ``occurrence_id``, ``revision``, ``text`` and ``updated_at`` of each. The item a reminder links to,
        the names and the notification state of a full view are not resolved: the queue shows none of them."""
        access = self.caller(ctx, uow)
        ctx = access.ctx
        scope = self.namespace(ctx) + "/" + ctx.principal_id
        recipients = self.memo()["recipients"]
        args, found = {"states": ["due"], "all_scopes": True, "limit": MAX_PAGE}, []
        while True:
            binding, after = page_position(args, scope, "reminders_list")
            items, cursor = self.scan(uow, "state IN (?) AND recipient_id=?", ["due", ctx.principal_id], DUE_SORT, False, binding, after,
                                      MAX_PAGE, lambda row: self.reachable(access, row, uow, recipients))
            found.extend({"reminder_id": row["id"], "occurrence_id": row["current_occurrence_id"], "revision": row["revision"],
                          "text": row["text"], "updated_at": row["updated_at"]} for row in items)
            if cursor is None:
                return found
            args = {**args, "cursor": cursor}

    def scan(self, uow, where, values, key, descending, binding, after, want, accept):
        """A bounded keyset page over the reminders: at most SCAN_LIMIT rows are examined, whatever the visibility filter drops."""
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
            end = [page[-1]["sort_at"], page[-1]["id"]]
        elif exhausted:
            end = None
        else:
            end = last
        cursor = (base64.urlsafe_b64encode(canonical_bytes({"binding": binding, "after": end})).decode("ascii")
                  if end is not None else None)
        return page, cursor

    # ----- writes: the service functions the tools call, inside the caller's write unit ------------------------------------

    def target(self, uow, recipient_id):
        """``owner`` when the recipient is the installation owner, else ``agent`` (the schedule's ``action_ref_json.target``)."""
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
        """The canonical ``when_json`` of a reminder: ``{"kind":"once","at":<future instant with offset>}`` (stored with
        ``timezone`` UTC) or ``{"kind":"cron","cron":<five fields>,"timezone":<IANA name>}``. Nothing else is a reminder."""
        if not isinstance(when, dict):
            raise DomainError("validation_error", "Give when: once at a time, or cron with a timezone")
        if when.get("kind") == "once":
            return {"kind": "once", "at": timing.stamp(self.future(when.get("at") or "", now)), "timezone": "UTC"}
        if when.get("kind") == "cron":
            cron, name = timing.normalize_recurrence({"schedule": when.get("cron"), "timezone": when.get("timezone")})
            timing.first_slot_after(cron, name, now)
            return {"kind": "cron", "cron": cron, "timezone": name}
        raise DomainError("validation_error", "A reminder is once at a time, or cron with a timezone")

    def create(self, uow, ctx, payload, when, now=None):
        """Make a reminder: the ``reminders`` payload row and the ``schedules`` row with the same id; returns the id.

        ``payload``: ``text`` (1-240), optional ``recipient_id`` (default: the caller), ``time_critical``, ``linked_item`` and
        optionally ``id`` (kept when given: the id a tool made in prepare, or a calendar alert's deterministic one).
        ``when``: ``{"kind":"once","at":ISO with offset, strictly future}`` or ``{"kind":"cron","cron":"m h dom mon dow",
        "timezone":IANA}``. The schedule starts ``active`` with ``next_at`` NULL: the engine computes the first slot."""
        uow.require_write()
        access = self.caller(ctx, uow)
        ctx, now = access.ctx, (now if now is not None else self.clock())
        recipient = payload.get("recipient_id") or ctx.principal_id
        self.require_recipient(access, recipient)
        self.refuse_watcher(uow, recipient)
        if not self.recipient_ok(uow, recipient, ctx.project_id):
            raise DomainError("validation_error", "That recipient cannot receive reminders in this scope")
        text = self.clean_text(payload["text"])
        when = self.normalize_when(when, now)
        link = payload.get("linked_item")
        if link is not None:
            self.check_link(access, recipient, link, uow)
        identity = payload.get("id") or new_id()
        if uow.connection.execute("SELECT 1 FROM schedules WHERE id=? UNION SELECT 1 FROM reminders WHERE id=?", (identity, identity)).fetchone():
            raise DomainError("conflict", "A reminder with that id already exists")
        stamp = timing.stamp(now)
        uow.connection.execute(
            "INSERT INTO reminders(id,project_id,creator_id,authority_principal_id,recipient_id,text,linked_item_json,time_critical,"
            "generation,due_at,current_occurrence_id,defer_until,created_at) VALUES(?,?,?,?,?,?,?,?,1,NULL,NULL,NULL,?)",
            (identity, ctx.project_id, ctx.principal_id, ctx.principal_id, recipient, text,
             json.dumps(link, sort_keys=True) if link is not None else None, int(bool(payload.get("time_critical"))), stamp))
        uow.connection.execute(
            "INSERT INTO schedules(id,revision,scope,project_id,name,created_by,created_at,updated_by,updated_at,when_json,"
            "occurrence_count,next_at,last_slot,action_kind,action_ref_json,status,paused_reason,paused_by,approval_json,legacy_ref) "
            "VALUES(?,1,?,?,?,?,?,?,?,?,0,NULL,NULL,'message',?,'active',NULL,NULL,NULL,NULL)",
            (identity, "project" if ctx.project_id else "global", ctx.project_id, text[:NAME_LIMIT], ctx.principal_id, stamp,
             ctx.principal_id, stamp, when_text(when),
             when_text({"reminder_id": identity, "target": self.target(uow, recipient)})))
        return identity

    def schedule_update(self, uow, row, changes, actor, now):
        """One CAS write of ``changes`` on the reminder's schedule row, bumping its revision."""
        changes = {**changes, "revision": row["revision"] + 1, "updated_at": timing.stamp(now), "updated_by": actor}
        for key in ("when_json", "action_ref_json"):
            if key in changes:
                changes[key] = when_text(changes[key])
        cursor = uow.connection.execute(
            "UPDATE schedules SET " + ",".join(f"{key}=?" for key in changes) + " WHERE id=? AND revision=?",
            [*changes.values(), row["id"], row["revision"]])
        if cursor.rowcount != 1:
            raise DomainError("revision_conflict", "Reminder changed; read it again and use the current revision")

    @staticmethod
    def payload_update(uow, reminder_id, changes):
        if changes:
            uow.connection.execute("UPDATE reminders SET " + ",".join(f"{key}=?" for key in changes) + " WHERE id=?",
                                   [*changes.values(), reminder_id])

    def edit(self, uow, ctx, reminder_id, payload, when, expected_revision):
        """Change text, recipient, urgency, link and/or time of an active reminder; returns the reminder id.

        ``payload``: any of ``text``, ``recipient_id``, ``time_critical``, ``linked_item``. ``when``: a new time (see ``create``)
        or None to keep it. A new time or a recipient move closes the open occurrence (``rescheduled`` / ``recipient_changed``),
        bumps the generation and sends the schedule back to the engine (``next_at`` NULL, status active). Raises
        ``revision_conflict`` when ``expected_revision`` (the schedule revision) is not current, ``invalid_transition`` for an
        ended reminder, ``not_found`` for one the caller cannot reach."""
        uow.require_write()
        access = self.caller(ctx, uow)
        row = self.required(access, reminder_id, uow)
        self.revision(row, expected_revision)
        if row["sched_status"] == "ended":
            raise DomainError("invalid_transition", "Only an active reminder can be changed")
        now = self.clock()
        stamp = timing.stamp(now)
        changes, schedule_changes, close = {}, {}, None
        if "text" in payload:
            changes["text"] = self.clean_text(payload["text"])
        if "time_critical" in payload:
            changes["time_critical"] = int(bool(payload["time_critical"]))
        recipient = payload.get("recipient_id", row["recipient_id"])
        moved = recipient != row["recipient_id"]
        if moved:
            self.require_recipient(access, recipient)
            self.refuse_watcher(uow, recipient)
            if not self.recipient_ok(uow, recipient, row["project_id"]):
                raise DomainError("validation_error", "That recipient cannot receive reminders in this scope")
            changes["recipient_id"] = recipient
        link = payload["linked_item"] if "linked_item" in payload else stored_link(row)
        if link is not None and ("linked_item" in payload or moved):
            self.check_link(access, recipient, link, uow)
        if "linked_item" in payload:
            changes["linked_item_json"] = json.dumps(link, sort_keys=True) if link is not None else None
        retime = False
        if when is not None:
            same_once = (when.get("kind") == "once" and row["when"].get("kind") == "once" and isinstance(when.get("at"), str)
                         and timing.parse_at(when["at"]) == timing.parse_at(row["when"]["at"]))
            wanted = row["when"] if same_once else self.normalize_when(when, now)
            if wanted != row["when"]:
                retime = True
                schedule_changes.update(when_json=wanted, next_at=None, last_slot=None, status="active", paused_reason=None,
                                        paused_by=None)
        if retime or moved:
            # Origin stays creator_id; the actor who authorized this schedule or recipient is the one delivery rechecks.
            changes["authority_principal_id"] = access.ctx.principal_id
        if retime:
            changes.update(current_occurrence_id=None, generation=row["generation"] + 1)
            close = "rescheduled"
        elif moved:
            changes["generation"] = row["generation"] + 1
            if row["state"] == "due":
                changes["current_occurrence_id"] = None
                close = "recipient_changed"
                schedule_changes.update(self.fire_now(row, now))
        if "text" in changes:
            schedule_changes["name"] = changes["text"][:NAME_LIMIT]
        if moved:
            schedule_changes["action_ref_json"] = {"reminder_id": row["id"], "target": self.target(uow, recipient)}
        if not any(row.get(key) != value for key, value in changes.items()) and not schedule_changes:
            return reminder_id
        if close and row["current_occurrence_id"]:
            close_occurrence(uow.connection, row["current_occurrence_id"], close, stamp)
        self.payload_update(uow, row["id"], changes)
        self.schedule_update(uow, row, schedule_changes, access.ctx.principal_id, now)
        return reminder_id

    @staticmethod
    def fire_now(row, now):
        """Schedule changes that make the engine fire the reminder at ``now`` and then resume its own calendar."""
        stamp = timing.stamp(now)
        changes = {"next_at": stamp, "last_slot": None, "status": "active", "paused_reason": None, "paused_by": None}
        if row["when"].get("kind") == "once":
            changes["when_json"] = {**row["when"], "at": stamp}
        return changes

    def snooze(self, uow, ctx, reminder_id, until, *, occurrence_id=None):
        """Defer a scheduled or due reminder to ``until`` (ISO with offset, strictly future); returns the reminder id.

        The open occurrence closes ``snoozed``, the generation moves on and the schedule fires once at ``until`` (a one-off's
        time becomes ``until``; a recurring schedule keeps its cron, resumes it after that firing, and the slot it replaced is
        not fired). The recipient and the managers may snooze. ``invalid_transition`` for an ended reminder, or when
        ``occurrence_id`` (the one the caller saw) is no longer the current one."""
        uow.require_write()
        access = self.caller(ctx, uow)
        row = self.required(access, reminder_id, uow)
        if row["sched_status"] == "ended":
            raise DomainError("invalid_transition", "Only an active reminder can be snoozed")
        if occurrence_id is not None and row["current_occurrence_id"] != occurrence_id:
            raise DomainError("invalid_transition", "That reminder occurrence is no longer current; refresh before snoozing")
        now = self.clock()
        stamp = timing.stamp(now)
        until = self.future(until, now, "Snooze time")
        if row["current_occurrence_id"]:
            close_occurrence(uow.connection, row["current_occurrence_id"], "snoozed", stamp)
        self.payload_update(uow, row["id"], {"current_occurrence_id": None, "generation": row["generation"] + 1,
                                             "defer_until": None, "authority_principal_id": access.ctx.principal_id})
        changes = self.fire_now(row, until)
        self.schedule_update(uow, row, changes, access.ctx.principal_id, now)
        return reminder_id

    def dismiss(self, uow, ctx, reminder_id, *, occurrence_id=None):
        """Clear the current due occurrence; returns the reminder id.

        A recurring reminder stays scheduled for its next slot; a one-off is finished (schedule ``ended``). Pass the
        ``occurrence_id`` the caller saw to refuse a stale one. ``invalid_transition`` when nothing is due (or the occurrence is
        no longer current)."""
        uow.require_write()
        access = self.caller(ctx, uow)
        row = self.required(access, reminder_id, uow)
        if (row["state"] != "due" or (occurrence_id is not None and row["current_occurrence_id"] != occurrence_id)):
            raise DomainError("invalid_transition", "That reminder occurrence is no longer current; refresh before dismissing")
        now = self.clock()
        close_occurrence(uow.connection, row["current_occurrence_id"], "dismissed", timing.stamp(now))
        self.payload_update(uow, row["id"], {"current_occurrence_id": None})
        changes = {"status": "ended", "next_at": None} if row["when"].get("kind") == "once" else {}
        self.schedule_update(uow, row, changes, access.ctx.principal_id, now)
        return reminder_id

    def cancel(self, uow, ctx, reminder_id):
        """Stop the whole reminder or series and close its open occurrence; the schedule is ``ended``. Returns the id.
        ``invalid_transition`` when it is already finished."""
        uow.require_write()
        access = self.caller(ctx, uow)
        row = self.required(access, reminder_id, uow)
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
        """Cancel the live reminders agents set for agents about a Task that has just closed; returns how many.

        Such a reminder exists to come back to the work, and the work is over. A reminder addressed to a person is left
        alone whoever created it: the owner may have asked for it for a reason the Task's state does not show."""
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

    # ----- occurrence validity, for delivery ---------------------------------------------------------------------------

    def payload(self, row, occurrence):
        return {"reminder_id": row["id"], "occurrence_id": occurrence["id"], "revision": row["revision"],
                "recipient_id": row["recipient_id"], "creator_id": row["creator_id"], "project_id": row["project_id"],
                "text": row["text"], "due_at": occurrence["due_at"], "linked_item": stored_link(row),
                "time_critical": bool(row["time_critical"]), "recurring": row["schedule"] is not None}

    def current_occurrence(self, uow, occurrence_id):
        """The canonical payload while the occurrence is still the reminder's current due one, its recipient and scheduling
        authority remain allowed and both can still read the saved link; None for anything stale, superseded, snoozed, dismissed,
        cancelled or revoked. The due record and pending delivery are kept while it is None. An internal validity lookup, not
        public authorization."""
        occurrence = uow.connection.execute("SELECT * FROM reminder_occurrences WHERE id=?", (occurrence_id,)).fetchone()
        if occurrence is None or occurrence["close_reason"] is not None:
            return None
        row = self.load(uow, occurrence["reminder_id"])
        if (row is None or row["state"] != "due" or row["current_occurrence_id"] != occurrence_id
                or row["recipient_id"] != occurrence["recipient_id"] or not self.deliverable(uow, row)):
            return None
        return self.payload(row, occurrence)

    def visible_occurrence(self, ctx, uow, occurrence_id):
        """The payload for the occurrence's own recipient under current permissions; None when the recipient cannot currently read
        the saved link (``current_occurrence`` has already required the same of the authorizing principal). Manager read rights
        never make another recipient's notice visible."""
        payload = self.current_occurrence(uow, occurrence_id)
        if payload is None or ctx.principal_id != payload["recipient_id"]:
            return None
        try:
            ctx = self.app.current_context(ctx, uow)
            project = None if ctx.principal_kind == "human" else payload["project_id"]
            selected = self.app.current_context(replace(ctx, project_id=project, review_project_id=project), uow)
            decision = self.act_decision(selected, uow, "project:" + project if project else "global")
        except DomainError:
            return None
        if decision is not None and decision.mode != "allow":
            return None
        link = payload["linked_item"]
        if link is not None and self.read_link(ctx, link, uow) is None:
            return None
        return {**payload, "link_available": True}

    def act_decision(self, ctx, uow, namespace):
        """The policy decision for the recipient's own snooze/dismiss tool, or None where that tool is not registered."""
        try:
            descriptor = self.app.registry.get(ACT)
        except (DomainError, KeyError, LookupError):
            return None
        return self.app.authorize(ctx, descriptor, (), uow, namespace=namespace)

    # ----- the bounded reminder pass ---------------------------------------------------------------------------------------

    def reconcile(self, uow):
        """Publish pending occurrences within the caller's write unit and a small budget. Due selection is not here: the
        schedules engine claims a due slot (it makes the occurrence); this only hands the occurrence to delivery. Default
        enrollment has its own bounded pass afterwards. A failing row is isolated by a savepoint and retried later."""
        stamp = timestamp(self.clock)
        published = self.publish_pending(uow, stamp, time.monotonic()) if self.delivery is not None else 0
        self.defaults.reconcile(uow)
        return {"published": published}

    def publish_pending(self, uow, stamp, started):
        """Hand pending current occurrences to delivery, a few per recipient so one unconfigured oldest row cannot starve others.
        The Watcher's are left out altogether: they are never delivered, so they are not retried either."""
        pending = [row["id"] for row in uow.connection.execute(
            "SELECT id FROM (SELECT o.id AS id, o.created_at AS created_at, ROW_NUMBER() OVER (PARTITION BY o.recipient_id "
            "ORDER BY COALESCE(o.retry_at, o.created_at), o.id) AS rn FROM reminder_occurrences o "
            "WHERE o.receipt_json IS NULL AND o.close_reason IS NULL AND (o.retry_at IS NULL OR o.retry_at <= ?) "
            "AND o.recipient_id NOT IN (SELECT agent_id FROM agent_profiles WHERE json_extract(profile_json,'$.role.id')=?)) "
            "WHERE rn <= ? ORDER BY rn, created_at, id LIMIT ?", (stamp, WATCHER_ROLE, PUBLISH_PER_RECIPIENT, PUBLISH_BATCH))]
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
            attempts = uow.connection.execute("SELECT attempts FROM reminder_occurrences WHERE id=?", (occurrence_id,)).fetchone()["attempts"]
            wait = min(RETRY_CAP_SECONDS, RETRY_BASE_SECONDS * 2 ** min(attempts, 6))
            uow.connection.execute("UPDATE reminder_occurrences SET attempts=attempts+1, retry_at=? WHERE id=?",
                                   (timing.stamp(timing.parse_stamp(stamp) + timedelta(seconds=wait)), occurrence_id))
        return published

    def record_receipt(self, uow, occurrence_id, receipt, stamp):
        # The declared set, ready or not: a receipt a transport stored while it was ready stays accepted after it stops
        # counting (an extension that is not set up gives no new receipt, but its old rows keep reading).
        if not isinstance(receipt, dict) or receipt.get("kind") not in {"inbox", *(extension.id for extension in self.runtime.selection.extensions if extension.owner_notifications() is not None)}:
            raise DomainError("invalid_receipt", "Reminder delivery returned an unrecognized receipt")
        uow.connection.execute("UPDATE reminder_occurrences SET receipt_json=?, published_at=?, retry_at=NULL WHERE id=? AND receipt_json IS NULL",
                               (json.dumps(plain(receipt), sort_keys=True), stamp, occurrence_id))
