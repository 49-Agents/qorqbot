import hashlib
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import IDENTITY, PlanBuilder, schema, timestamp
from qorqut_operations.contracts import DomainError, FieldChange, OperationResult, PreviewResource, StructuredPreview, plain
from qorqut_operations.tasks import links as task_links
from qorqut_operations.tasks.lookup import TaskLookup
from qorqut_operations.tasks.outcomes import open_outcome_warnings
from qorqut_system import private_files

from qorqut.agents.session_access import is_session
from qorqut.composition import outbound_attempt_service as attempts

from . import invite
from .providers import Provider, digest

CAPABILITY = "manage_calendar"
READS = CALENDARS, EVENTS, EVENT_GET = "calendar_calendars_list", "calendar_events_list", "calendar_event_get"
WRITES = CREATE, UPDATE, DELETE, RESPOND = ("calendar_event_create", "calendar_event_update", "calendar_event_delete",
                                            "calendar_event_respond")
DELIVERS = {tool: action for action, tool in invite.TOOLS.items()}
CHANNEL = "calendar"
DELETED_BEFORE = "An earlier identical event was created and later deleted."
NOTE = ("This calendar connection only saves guests on the event. It sent them nothing: "
        "give them the details yourself, with the owner's approval.")
UNCONFIRMED = ("Not confirmed whether the guests were told. This calendar connection does not report it, and the calendar "
               "behind it usually emails guests itself (a calendar synced with Google sends Google's invitations, updates "
               "and cancellations). Assume they were told and send no second invitation. Do not tell the owner they were "
               "or were not sent anything until you have seen a record of it (the guests' replies on the event, or the "
               "calendar's notices in the owner's mailbox); until then, say it is not confirmed.")
DELIVERY_FAILED = ("Fastmail could not deliver the invitation to the guests marked failed; tell the owner and do not say "
                   "they were invited.")
DELIVERY_PENDING = ("Fastmail has not confirmed delivery to the guests marked pending or unknown; read the event again "
                    "before telling the owner they were invited.")
CANCELLATION = ("Fastmail sends the cancellation itself but does not report it for a deleted event; tell the owner it is "
                "not confirmed.")


def _described(value, key):
    return {**value, "description": instruction_text(key)}


TEXT = {"type": "string", "maxLength": 4000}
ID = {"type": "string", "minLength": 1, "maxLength": 2000}
ADDRESS = {"type": "string", "format": "email", "maxLength": 254}
TIME = _described({"type": "string", "minLength": 10, "maxLength": 80}, "operations-iso-date-for-all-day-events-or-iso")
FIELDS = {
    "title": {"type": "string", "minLength": 1, "maxLength": 1000},
    "start": TIME, "end": TIME,
    "timezone": _described({"type": "string", "maxLength": 100}, "operations-iana-timezone-e-g-america-new-york-required"),
    "description": TEXT, "location": TEXT,
    "attendees": {"type": "array", "maxItems": 100, "uniqueItems": True, "items": ADDRESS},
    "recurrence": _described({"type": "array", "maxItems": 20, "items": TEXT},
                             "operations-icalendar-rrule-exdate-rdate-lines-removes-recurrence-series"),
    "reminders": _described({"type": "array", "maxItems": 5, "uniqueItems": True,
                             "items": {"type": "integer", "minimum": 0, "maximum": 40320}},
                            "operations-popup-reminders-in-minutes-before-start-disables-event"),
    "google_meet": _described({"type": "boolean"}, "operations-create-a-google-meet-link-on-a-google"),
}
TARGET = {"connection_id": ID, "calendar_id": ID}
EVENT = {**TARGET, "event_id": ID}
VERSION = {**EVENT, "revision": ID}
CHANGES = {**schema(FIELDS), "minProperties": 1}
INVITE_SCHEMA = {**schema({**TARGET, "action": {"enum": list(invite.TOOLS)}, **FIELDS, "organizer": ADDRESS, "task": IDENTITY,
                    "event_id": ID, "revision": ID, "changes": CHANGES}, (*TARGET, "action")),
          "allOf": [{"if": {"properties": {"action": {"const": "create"}}, "required": ["action"]},
                     "then": {"required": ["task"]}}]}
# action -> (fields it needs, fields of another action)
SHAPES = {
    "create": (("title", "start", "end"), ("event_id", "revision", "changes")),
    "edit": (("event_id", "revision"), (*FIELDS, "organizer")),
    "cancel": (("event_id", "revision"), (*FIELDS, "organizer", "changes", "task")),
}
DIRECT = {
    CALENDARS: (schema(), "List connected calendars and organizer addresses. Credentials are never returned."),
    EVENTS: (schema({**TARGET, "start": TIME, "end": TIME, "cursor": ID,
                     "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, (*TARGET, "start", "end")),
             "Read current events in a date range from one calendar, including recurring occurrences and invitation "
             "response status. A linked event shows its Task."),
    EVENT_GET: (schema(EVENT, EVENT), "Read one current event, including its revision. A linked event shows its Task. "
                                      "Use a series_id to read a recurring master before editing the series."),
    CREATE: (schema({**TARGET, **FIELDS, "organizer": ADDRESS, "task": IDENTITY}, (*TARGET, "title", "start", "end", "task")),
             "Create an event immediately. The required task is the Task id for this event: reading the event later shows "
             "its Task, so the Task's decisions and facts are at hand. Supports recurrence, popup reminders, and Google "
             "Meet on Google events. An event with guests other than the owner is held for the owner: call "
             "calendar_event_invite."),
    UPDATE: ({**schema({**VERSION, "task": IDENTITY, "changes": CHANGES}, VERSION),
              "anyOf": [{"required": ["task"]}, {"required": ["changes"]}]},
             "Edit supplied fields immediately; other fields are preserved. Optional task replaces the linked Task; a "
             "task-only update reads the event but does not change it at the provider. Use a master ID to edit the whole "
             "series. A change to an event that has guests other than the owner is held for the owner: call "
             "calendar_event_invite."),
    DELETE: (schema(VERSION, VERSION), "Delete an event immediately. A master ID deletes the series. Deleting an event "
             "that has guests other than the owner is held for the owner: call calendar_event_invite."),
    RESPOND: (schema({**VERSION, "response": {"enum": ["accepted", "declined", "tentative"]}, "attendee": ADDRESS},
                     (*VERSION, "response", "attendee")),
              "Accept, decline or tentatively respond to an invitation as a configured attendee; the provider sends the RSVP."),
}
INVITE_HELP = (
    "Create, change or cancel an event that invites other people, on any calendar connection. The owner approves the exact "
    "event, time and people first; nothing is sent to anyone before that. After approval the result's invitations field "
    "says whether the guests were told: sent true means the provider sent it; sent null means it is not confirmed (read "
    "its note). A change that invites nobody else belongs to the direct calendar tools. On create, task is the required "
    "Task id: reading the event later shows its Task, so the Task's decisions and facts are at hand. On edit, optional "
    "task replaces the linked Task alongside event changes.")


def _refused(error):
    """Whether a sent create certainly made nothing (HTTP 4xx or an adapter refusal); else its result is unknown."""
    if not isinstance(error, DomainError) or getattr(error, "accepted", False):
        return False
    status = getattr(error, "status", None)
    return 400 <= status < 500 if status is not None else error.code in ("validation_error", "idempotency_conflict")


def _deleted(result):
    return result.get("event", {}).get("status") == "cancelled"


def _deleted_refusal():
    return DomainError("idempotency_conflict", "This create made an event that was later deleted. Use a new idempotency "
                                               "key to create it again.")


def _found(provider, calendar_id, key):
    """An earlier create with ``key`` as a result; None when the provider says it made nothing."""
    try:
        return {"event": provider.find_created(calendar_id, key)}
    except DomainError as error:
        if error.code != "not_found":
            raise


def _plan(ctx, operation, args, options, title):
    """A plan builder holding the provider's create identity, derived from the request key."""
    key = hashlib.sha256(f"{ctx.principal_id}:{options.idempotency_key}".encode()).hexdigest()
    builder = PlanBuilder(ctx, operation, args, title)
    builder.resources.append(PreviewResource("calendar_request", key, "Provider request identity"))
    return builder, key


def _unpack(plan):
    """``(all arguments, those of the provider call, request key)`` of a direct write."""
    args = plain(plan.arguments)
    return (args, {name: value for name, value in args.items() if name != "task"},
            plan.preview["resources"][0]["resource_id"])


class CalendarOperations:
    def __init__(self, runtime, *, config=None, transport=None, providers=None, connections=None, sends_invitations=None):
        """``providers``: connection ``provider`` name -> adapter class. ``connections``: name -> function returning that
        extension's own ``{connection_id: config}``. ``sends_invitations``: name -> bool (absent: cannot say)."""
        self.runtime, self.config_override, self.transport = runtime, config, transport
        # Not copied: an extension that is not ready yet appears in these maps later.
        self.providers = providers if providers is not None else {}
        self.connections = connections if connections is not None else {}
        self.sends_invitations = sends_invitations if sends_invitations is not None else {}
        self.outcomes = {}  # payload hash -> result of ``external``
        self.unrecorded = {}  # approved creates whose attempt ``invite_failed`` writes after a rollback
        self.notes = {}  # payload hash -> warnings of that result
        self.lock = threading.Lock()

    def access(self, ctx, uow):
        if ctx.project_id or CAPABILITY not in ctx.global_capabilities:
            raise DomainError("forbidden", "Calendar tools require the Global calendar grant")
        # A grant is reused within its unit while the connection has changed no row; a refusal is never kept.
        memo, changes = getattr(uow, "memo", None), getattr(uow.connection, "total_changes", None)
        key = ("calendar_access", id(self), ctx.principal_kind, ctx.principal_id)
        kept = memo is not None and changes is not None
        if not kept or memo.get(key) != changes:
            self._grant(ctx, uow)
            if kept:
                memo[key] = changes

    def _grant(self, ctx, uow):
        installation = uow.repository("installation").get("service") or {}
        if ctx.principal_kind == "human" and installation.get("owner_principal_id") == ctx.principal_id:
            return
        if ctx.principal_kind == "agent":
            from qorqut.management import ManagementService
            profile, _ = self.runtime.resolver.profile(ctx.principal, connection=uow.connection)
            coordinator = (profile.data["role"]["id"] == "ordubashy"
                           and ManagementService._coordinator(uow) == ctx.principal_id)
            if profile.data["status"] == "active" and (coordinator or is_session(uow.connection, ctx.principal_id)):
                return
        raise DomainError("forbidden", "Private calendars belong to the owner, configured Ordubashy and sessions "
                                       "started with the calendar toolkit")

    def register(self):
        register = self.runtime.registry.register
        common = dict(scope_kinds={"global"}, global_capability=CAPABILITY, resolve_namespace=lambda c, a: "global")
        guarded = dict(validate_targets=self.validate_targets, replay_validator=lambda c, a, r, u: self.access(c, u))

        def direct(name, arguments, description):
            if name in READS:
                how = dict(effect_kind="read", external_read=True,
                           read=lambda c, a, o, u: self.read(c, a, u, name),
                           read_outside=lambda c, a, o: self.read_outside(c, a, name))
            else:
                how = dict(effect_kind="compound", prepare=lambda c, a, o, u: self.prepare(c, a, o, u, name),
                           external=self.external, apply=self.apply, **guarded)
            register(OperationDescriptor(name, arguments, supports_signoff=False, exposure={"mcp", "dashboard"},
                                         description=description, **common, **how))

        for name, (arguments, description) in DIRECT.items():
            direct(name, arguments, description)
        register(OperationDescriptor(
            invite.INVITE, INVITE_SCHEMA, effect_kind="compound", supports_signoff=True, exposure={"mcp"},
            default_mode="signoff", description=INVITE_HELP, prepare=self.prepare_invite, apply=self.apply_invite,
            apply_failed=self.invite_failed, **common, **guarded))
        return self

    def config(self):
        if self.config_override is not None:
            return self.config_override
        found = self.file_connections()
        for held in self.connections.values():
            for name, value in held().items():
                found.setdefault(name, value)  # ``calendar.json`` wins
        return found

    def file_connections(self):
        path = Path(os.environ.get("QORQUT_CALENDAR_CONFIG", self.runtime.workspace / "config/calendar.json"))
        if not path.exists():
            return {}
        try:
            resolved = Path(os.path.realpath(path))  # a link is followed: the file it reaches must be private
            if private_files.is_private(private_files.stat_entry(resolved.parent, resolved.name)):
                value = json.loads(path.read_text())
                if isinstance(value, dict) and isinstance(value.get("connections", {}), dict):
                    return value.get("connections", {})
        except (OSError, ValueError):
            pass
        raise DomainError("invalid_configuration", "Calendar configuration must be valid private JSON (chmod 600)")

    def provider(self, connection_id, config=None):
        """The adapter of one connection; ``config`` is the whole connection table, if already read."""
        config = (self.config() if config is None else config).get(connection_id)
        if not config:
            raise DomainError("not_found", "Calendar connection is not configured")
        name = config.get("provider")
        adapter = self.providers.get(name) if isinstance(name, str) else None
        if not adapter:
            label = name[:40] if isinstance(name, str) and name.isidentifier() else "configured"
            raise DomainError("provider_unavailable", f"The {label} calendar provider is not installed on this host")
        return adapter(connection_id, config, transport=self.transport)

    def task(self, ctx, identity, uow):
        tasks = SimpleNamespace(application=self.runtime.application)
        identity, places = TaskLookup(tasks).find(ctx, uow, identity)
        if places:
            try:
                return task_links.resolve(tasks, ctx, {"project_id": places[0]["project_id"], "task_id": identity}, uow)
            except DomainError as error:
                if error.code not in task_links.HIDDEN:
                    raise
        raise DomainError("not_found", "Task does not exist or is unavailable")

    def validate_targets(self, ctx, plan, uow):
        self.access(ctx, uow)
        if "task" in plan.arguments:
            self.task(ctx, plan.arguments["task"], uow)

    @staticmethod
    def _linked(uow, args, event_id):
        row = uow.connection.execute(
            "SELECT task_id FROM calendar_event_tasks WHERE connection_id=? AND calendar_id=? AND event_id=?",
            (args["connection_id"], args["calendar_id"], event_id)).fetchone()
        return row["task_id"] if row else None

    def annotate(self, ctx, args, result, uow, operation):
        if operation == CALENDARS:
            return result
        shown = {}
        for event in result["events"] if operation == EVENTS else [result["event"]]:
            candidates = (event.get("id") or event.get("event_id") or args.get("event_id"), event.get("series_id"))
            found = (self._linked(uow, args, candidate) for candidate in dict.fromkeys(candidates) if candidate)
            identity = next(filter(None, found), None)
            if identity is None:
                continue
            if identity not in shown:
                try:
                    task = self.task(ctx, identity, uow)
                    shown[identity] = {"id": task["id"], "title": task["title"]}
                except DomainError as error:
                    if error.code != "not_found":
                        raise
                    shown[identity] = {"id": identity}
            event["task"] = shown[identity]
        return result

    def close(self, ctx, args, operation, result, uow, *, warnings=()):
        closed = []
        if operation == DELETE:
            linked = self._linked(uow, args, args["event_id"])  # before ``link`` deletes it
            if linked:
                tasks = SimpleNamespace(application=self.runtime.application)
                identity, places = TaskLookup(tasks).find(ctx, uow, linked)
                closed = [(place["project_id"], identity) for place in places]
        self.link(ctx, args, operation, result, uow)
        return OperationResult.ok(
            result, warnings=(*open_outcome_warnings(self.runtime.application, ctx, closed, uow), *warnings))

    def link(self, ctx, args, operation, result, uow):
        if operation == DELETE:
            uow.connection.execute("DELETE FROM calendar_event_tasks WHERE connection_id=? AND calendar_id=? AND event_id=?",
                                   (args["connection_id"], args["calendar_id"], args["event_id"]))
        elif operation in (CREATE, UPDATE) and "task" in args:
            task = self.task(ctx, args["task"], uow)
            event = result.get("event", {})
            event_id = args["event_id"] if operation == UPDATE else event.get("id") or event.get("event_id")
            if not event_id:
                raise DomainError("calendar_provider_error", "Calendar provider returned no event id")
            uow.connection.execute(
                "INSERT INTO calendar_event_tasks(connection_id,calendar_id,event_id,task_id,created_by,created_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(connection_id,calendar_id,event_id) DO UPDATE SET "
                "task_id=excluded.task_id,created_by=excluded.created_by,created_at=excluded.created_at",
                (args["connection_id"], args["calendar_id"], event_id, task["id"], ctx.principal_id, timestamp()))
            if operation == UPDATE and "changes" not in args:
                event["task"] = {"id": task["id"], "title": task["title"]}

    def _answer(self, args, operation, config):
        if operation == CALENDARS:
            calendars, errors = [], []
            for identity in config:
                try:
                    with self.provider(identity, config) as provider:
                        calendars.extend(provider.calendars())
                except DomainError as error:
                    errors.append({"connection_id": identity, "code": error.code, "message": error.message})
            return {"calendars": calendars, "errors": errors, "configured": bool(config)}
        with self.provider(args["connection_id"], config) as provider:
            if operation == EVENTS:
                return provider.events(plain(args))
            return {"event": provider.get(args["calendar_id"], args["event_id"])}

    def read(self, ctx, args, uow, operation):
        self.access(ctx, uow)
        return self.annotate(ctx, args, self._answer(args, operation, self.config()), uow, operation)

    def read_outside(self, ctx, args, operation):
        """``read`` with no database unit open while a provider is asked."""
        with self.runtime.database.read() as uow:
            self.access(ctx, uow)
        result = self._answer(args, operation, self.config())
        if operation == CALENDARS:
            return result
        with self.runtime.database.read() as uow:
            self.access(ctx, uow)
            return self.annotate(ctx, args, result, uow, operation)

    def prepare(self, ctx, args, options, uow, operation):
        self.access(ctx, uow)
        if "task" in args:
            self.task(ctx, args["task"], uow)
        if operation != UPDATE or "changes" in args:
            self.held_change(ctx, operation, args)
        return _plan(ctx, operation, args, options, "Calendar change")[0].build()

    def external(self, ctx, plan):
        if plan.operation_name == CREATE:
            self.outcomes[plan.payload_hash] = self.create_once(ctx, plan)
            return
        with self.lock, self.provider(plan.arguments["connection_id"]) as provider:
            args, mutation, key = _unpack(plan)
            if plan.operation_name == UPDATE and "changes" not in args:  # relinks the Task only
                event = provider.get(args["calendar_id"], args["event_id"])
                if event.get("revision") != args["revision"]:
                    raise DomainError("revision_conflict", "Read the event again before changing it")
                result = {"event": event}
            else:
                result = provider.mutate(plan.operation_name, {**mutation, "request_key": key})
                result = self.invitation_result(plan.operation_name, plan.arguments, result)
            self.outcomes[plan.payload_hash] = result

    def _earlier(self, uow, target, content):
        """The unsettled attempt at this same create, which must not still be running."""
        earlier = attempts.find_unsettled(uow.connection, CHANNEL, target, content)
        if earlier and attempts.running(earlier["id"]):
            raise self.outcome_unknown(earlier["id"])
        return earlier

    def _record(self, ctx, task, target, content, key, uow):
        return {"channel": CHANNEL, "target": target, "operation": CREATE, "request_key": key, "content_hash": content,
                "principal_id": ctx.principal_id, "task_id": self.task(ctx, task, uow)["id"]}

    def create_once(self, ctx, plan):
        # Database units are never opened under ``self.lock``: ``apply_invite`` takes that lock while holding the writer.
        args, mutation, own = _unpack(plan)
        target, content = self.create_identity(mutation)
        self.notes.pop(plan.payload_hash, None)
        while True:
            attempt_id, key = None, own
            try:
                with self.runtime.database.transaction() as uow:
                    earlier = self._earlier(uow, target, content)
                    if earlier:
                        identity, key = earlier["id"], earlier["request_key"]
                    else:
                        identity = attempts.begin(uow.connection,
                                                  **self._record(ctx, args["task"], target, content, key, uow))
                    attempts.hold(identity)  # before the commit: no call may see the row without seeing it run
                    attempt_id = identity
                result, found = self.send_create(args["connection_id"], args["calendar_id"],
                                                 {**mutation, "request_key": key}, attempt_id, verify=bool(earlier))
            finally:
                if attempt_id is not None:
                    attempts.release(attempt_id)
            if not _deleted(result):
                return self.invitation_result(CREATE, args, result)
            if not found or key == own:
                raise _deleted_refusal()
            # The earlier create landed and is now settled: go round once more as a new call.
            self.notes[plan.payload_hash] = (DELETED_BEFORE,)

    @staticmethod
    def create_identity(args):
        return json.dumps([args["connection_id"], args["calendar_id"]]), digest(args)

    def send_create(self, connection_id, calendar_id, mutation, attempt_id, *, verify):
        """``(result, whether it is the earlier event)``; with ``verify`` sends only if the earlier create made nothing."""
        result, sending = None, False
        try:
            with self.lock, self.provider(connection_id) as provider:
                if verify:
                    result = _found(provider, calendar_id, mutation["request_key"])
                if result is None:
                    sending = True
                    result = provider.mutate(CREATE, mutation)
        except BaseException as error:
            unread = verify and not sending
            with self.runtime.database.transaction() as uow:
                if unread or (sending and not _refused(error)):
                    attempts.mark_unknown(uow.connection, attempt_id)
                else:
                    attempts.settle(uow.connection, attempt_id, "failed")
            if unread and isinstance(error, Exception):
                raise self.outcome_unknown(attempt_id) from None
            raise
        with self.runtime.database.transaction() as uow:
            attempts.settle(uow.connection, attempt_id, "succeeded", result.get("event", {}).get("id"))
        return result, not sending

    @staticmethod
    def outcome_unknown(attempt_id):
        return DomainError("outcome_unknown",
                           f"An earlier create of this same event (outbound attempt {attempt_id}) has no known result and "
                           "must be verified first. Nothing was sent. Try again once the calendar can be read.",
                           retryable=True)

    def apply(self, ctx, plan, uow):
        self.access(ctx, uow)
        result = self.outcomes.pop(plan.payload_hash)
        return self.close(ctx, plan.arguments, plan.operation_name, result, uow,
                          warnings=self.notes.pop(plan.payload_hash, ()))

    def invitation_result(self, operation, args, result):
        if operation not in DELIVERS:
            return result
        config = self.config()[args["connection_id"]]
        own = invite.addresses(config)
        if operation != DELETE and not invite.people(result.get("event", {}).get("attendees")) - own:
            return result
        sent = self.sends_invitations.get(config.get("provider"))
        if operation == DELETE and sent is None:
            told = {"sent": None, "note": CANCELLATION}
        # A delivery reported per guest beats what the provider declares.
        elif guests := self.reported_guests(result, own):
            failed = "failed" in guests.values()
            told = {"sent": True} if set(guests.values()) == {"sent"} else {
                "sent": False if failed else None, "guests": guests,
                "note": DELIVERY_FAILED if failed else DELIVERY_PENDING}
        elif sent is None:
            told = {"sent": None, "note": UNCONFIRMED}
        else:
            told = {"sent": sent} if sent else {"sent": sent, "note": NOTE}
        return {**result, "invitations": told}

    @staticmethod
    def reported_guests(result, own):
        """``{address: delivery}`` of the non-owner attendees the provider reported a delivery for."""
        found = {}
        for row in result.get("event", {}).get("attendees") or ():
            if isinstance(row, dict) and row.get("delivery"):
                address = str(row.get("email", "")).strip().lower()
                if address not in own:
                    found[address] = row["delivery"]
        return found

    def refuses(self, provider):
        """Whether the adapter overrides ``guest_changes``; one that does not is neither asked nor opened."""
        return getattr(type(provider), "guest_changes", None) not in (None, Provider.guest_changes)

    def _told(self, action, args, config):
        """``(current event, whether others than the owner are told)``; raises when another provider invites them."""
        own, current, elsewhere = invite.addresses(config), None, None
        if action == "create":
            told = invite.guests(action, args, current, own)
            if told:
                provider = self.provider(args["connection_id"])
                if self.refuses(provider):
                    with provider:
                        elsewhere = provider.guest_changes(args["calendar_id"])
        else:
            # One connection reads who is on the event and whether this calendar invites them itself.
            with self.provider(args["connection_id"]) as provider:
                current = provider.get(args["calendar_id"], args["event_id"])
                told = invite.guests(action, args, current, own)
                if told and self.refuses(provider):
                    elsewhere = provider.guest_changes(args["calendar_id"])
        if elsewhere:
            raise DomainError("calendar_guests_elsewhere", elsewhere)
        return current, bool(told)

    def held_change(self, ctx, operation, args):
        """Refuse an agent's direct change that would tell other people; the owner's own changes are never held."""
        action = DELIVERS.get(operation)
        if action is None or ctx.principal_kind != "agent":
            return
        config = self.config().get(args["connection_id"])
        if invite.held(config) and self._told(action, args, config)[1]:
            raise DomainError("invite_signoff_required", invite.HELD)

    def invite_shape(self, action, args):
        needed, absent = SHAPES[action]
        for verb, names in (("needs", [name for name in needed if name not in args]),
                            ("takes no", [name for name in absent if name in args])):
            if names:
                raise DomainError("validation_error", f"A calendar_event_invite {action} {verb} {', '.join(names)}")
        if action == "edit" and "changes" not in args and "task" not in args:
            raise DomainError("validation_error", "A calendar_event_invite edit needs changes")

    def prepare_invite(self, ctx, args, options, uow):
        self.access(ctx, uow)
        action = args["action"]
        config = self.config().get(args["connection_id"])
        if not isinstance(config, dict):
            raise DomainError("not_found", "Calendar connection is not configured")
        if not invite.held(config):
            raise DomainError("no_invitation", invite.NOT_HELD.format(tool=invite.TOOLS[action]))
        self.invite_shape(action, args)
        if "task" in args:
            self.task(ctx, args["task"], uow)
        current, told = (None, False) if action == "edit" and "changes" not in args else self._told(action, args, config)
        if not told:
            raise DomainError("no_invitation", invite.ALONE.format(tool=invite.TOOLS[action]))
        builder, key = _plan(ctx, invite.INVITE, args, options, invite.TITLES[action])
        event = PreviewResource("calendar_invite", key, "Event invitation")
        builder.resources.append(event)
        rows = invite.card(action, args, current, invite.addresses(config))
        builder.previews.append(StructuredPreview(event, tuple(FieldChange(*row) for row in rows)))
        return builder.build()

    def apply_invite(self, ctx, plan, uow):
        # A Signoff operation may have no ``external`` phase, so the provider is called inside the applying transaction.
        self.access(ctx, uow)
        args = plain(plan.arguments)
        key = next(resource["resource_id"] for resource in plan.preview["resources"]
                   if resource["resource_type"] == "calendar_request")
        operation, mutation = invite.mutation(args["action"], args)
        warnings = ()
        if operation == CREATE:
            result, warnings = self.create_invited(ctx, plan, args, mutation, key, uow)
        else:
            with self.lock, self.provider(args["connection_id"]) as provider:
                result = provider.mutate(operation, {**mutation, "request_key": key})
        result = self.invitation_result(operation, args, result)
        return self.close(ctx, args, operation, result, uow, warnings=warnings)

    def create_invited(self, ctx, plan, args, mutation, key, uow):
        """``create_once`` in the applying transaction: ``(result, warnings)``; keeps in ``unrecorded`` what a rollback loses."""
        self.unrecorded.pop(plan.payload_hash, None)
        target, content = self.create_identity({**mutation, "connection_id": args["connection_id"]})
        own, warnings = key, ()
        landed = None  # (attempt id, event id) of an earlier attempt whose event was since deleted
        while True:
            earlier = self._earlier(uow, target, content)
            key = earlier["request_key"] if earlier else own
            record = self._record(ctx, args["task"], target, content, key, uow)
            attempt_id = earlier["id"] if earlier else attempts.begin(uow.connection, **record)
            kept = earlier["id"] if earlier else None  # a row begun here is gone after a rollback
            result, sending = None, False
            try:
                with self.lock, self.provider(args["connection_id"]) as provider:
                    if earlier:
                        result = _found(provider, args["calendar_id"], key)
                    if result is None:
                        sending = True
                        result = provider.mutate(CREATE, {**mutation, "request_key": key})
            except Exception as error:
                unread = bool(earlier) and not sending
                if unread or sending:
                    state = "failed" if sending and _refused(error) else "unknown"
                    self.unrecorded[plan.payload_hash] = (kept, record, state, None, landed)
                if unread:
                    raise self.outcome_unknown(kept) from None
                raise
            event_id = result.get("event", {}).get("id")
            attempts.settle(uow.connection, attempt_id, "succeeded", event_id)
            if not _deleted(result):
                # The event exists: should the application roll back, the next identical create verifies it.
                self.unrecorded[plan.payload_hash] = (kept, record, "unknown", None, landed)
                return result, warnings
            if sending or key == own:
                self.unrecorded[plan.payload_hash] = (kept, record, "succeeded", event_id, landed)
                raise _deleted_refusal()
            landed, warnings = (attempt_id, event_id), (DELETED_BEFORE,)

    def invite_failed(self, ctx, plan, error, uow):
        """Write the attempt of a rolled-back approved create; True when it is left unknown (the event may exist)."""
        found = self.unrecorded.pop(plan.payload_hash, None)
        if found is None:
            return
        attempt_id, record, state, event_id, landed = found
        if landed:
            attempts.settle(uow.connection, landed[0], "succeeded", landed[1])
        attempt_id = attempt_id or attempts.begin(uow.connection, **record)
        if state == "unknown":
            attempts.mark_unknown(uow.connection, attempt_id)
        else:
            attempts.settle(uow.connection, attempt_id, state, event_id)
        return state == "unknown"
