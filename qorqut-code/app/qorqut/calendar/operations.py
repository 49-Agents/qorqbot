"""Small native calendar surface shared by Ordubashy and the owner dashboard."""

from qorqut_agentic.behavior.tool_help import text as instruction_text

import hashlib
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.contracts import DomainError, FieldChange, OperationResult, PreviewResource, StructuredPreview, plain
from qorqut_operations.application.plans import IDENTITY, PlanBuilder, schema, timestamp
from qorqut_operations.tasks import links as task_links
from qorqut_operations.tasks.lookup import TaskLookup
from qorqut_operations.tasks.outcomes import open_outcome_warnings
from qorqut.agents.session_access import is_session
from qorqut.composition import outbound_attempt_service as attempts
from qorqut_system import private_files

from . import invite
from .providers import Provider

CAPABILITY = "manage_calendar"
READS = ("calendar_calendars_list", "calendar_events_list", "calendar_event_get")
WRITES = ("calendar_event_create", "calendar_event_update", "calendar_event_delete", "calendar_event_respond")
# The direct tools the invite Signoff stands in for, by the change they make (``calendar_event_respond`` never counts).
DELIVERS = {tool: action for action, tool in invite.TOOLS.items()}
CHANNEL = "calendar"  # this surface's channel in the outbound attempt record
DELETED_BEFORE = "An earlier identical event was created and later deleted."
# What a change result with guests on it says about them, by what the provider declares. False: it certainly tells nobody.
NOTE = ("This calendar connection only saves guests on the event. It sent them nothing: "
        "give them the details yourself, with the owner's approval.")
# None: it cannot say (a Fastmail calendar may be synced with Google, which emails guests, or schedule by email itself).
UNCONFIRMED = ("Not confirmed whether the guests were told. This calendar connection does not report it, and the calendar "
               "behind it usually emails guests itself (a calendar synced with Google sends Google's invitations, updates "
               "and cancellations). Assume they were told and send no second invitation. Do not tell the owner they were "
               "or were not sent anything until you have seen a record of it (the guests' replies on the event, or the "
               "calendar's notices in the owner's mailbox); until then, say it is not confirmed.")
# A provider that reports each guest's delivery (Fastmail, RFC 6638) is believed over its static declaration.
DELIVERY_FAILED = ("Fastmail could not deliver the invitation to the guests marked failed; tell the owner and do not say "
                   "they were invited.")
DELIVERY_PENDING = ("Fastmail has not confirmed delivery to the guests marked pending or unknown; read the event again "
                    "before telling the owner they were invited.")
# Fastmail schedules a cancellation itself, but it reads delivery from the stored event, which a deletion removes.
CANCELLATION = ("Fastmail sends the cancellation itself but does not report it for a deleted event; tell the owner it is "
                "not confirmed.")
TEXT = {"type": "string", "maxLength": 4000}
ID = {"type": "string", "minLength": 1, "maxLength": 2000}
ADDRESS = {"type": "string", "format": "email", "maxLength": 254}
TIME = {"type": "string", "minLength": 10, "maxLength": 80,
        "description": instruction_text('operations-iso-date-for-all-day-events-or-iso')}
FIELDS = {
    "title": {"type": "string", "minLength": 1, "maxLength": 1000},
    "start": TIME, "end": TIME,
    "timezone": {"type": "string", "maxLength": 100, "description": instruction_text('operations-iana-timezone-e-g-america-new-york-required')},
    "description": TEXT, "location": TEXT,
    "attendees": {"type": "array", "maxItems": 100, "uniqueItems": True, "items": ADDRESS},
    "recurrence": {"type": "array", "maxItems": 20, "items": TEXT,
                   "description": instruction_text('operations-icalendar-rrule-exdate-rdate-lines-removes-recurrence-series')},
    "reminders": {"type": "array", "maxItems": 5, "uniqueItems": True,
                  "items": {"type": "integer", "minimum": 0, "maximum": 40320},
                  "description": instruction_text('operations-popup-reminders-in-minutes-before-start-disables-event')},
    "google_meet": {"type": "boolean", "description": instruction_text('operations-create-a-google-meet-link-on-a-google')},
}
TARGET = {"connection_id": ID, "calendar_id": ID}
EVENT = {**TARGET, "event_id": ID}
VERSION = {**EVENT, "revision": ID}
# The held tool carries one of three shapes; what each one needs and what it does not take is checked in ``shape``.
INVITE = {**schema({**TARGET, "action": {"enum": list(invite.ACTIONS)}, **FIELDS, "organizer": ADDRESS, "task": IDENTITY,
                 "event_id": ID, "revision": ID, "changes": {**schema(FIELDS), "minProperties": 1}},
                (*TARGET, "action")),
          "allOf": [{"if": {"properties": {"action": {"const": "create"}}, "required": ["action"]},
                     "then": {"required": ["task"]}}]}
# Per action: the fields it needs, and the fields that belong to another action of the same tool.
SHAPES = {
    "create": (("title", "start", "end"), ("event_id", "revision", "changes")),
    "edit": (("event_id", "revision"), (*FIELDS, "organizer")),
    "cancel": (("event_id", "revision"), (*FIELDS, "organizer", "changes", "task")),
}
SCHEMAS = {
    READS[0]: schema(),
    READS[1]: schema({**TARGET, "start": TIME, "end": TIME,
                     "cursor": ID, "limit": {"type": "integer", "minimum": 1, "maximum": 200}},
                    (*TARGET, "start", "end")),
    READS[2]: schema(EVENT, EVENT),
    WRITES[0]: schema({**TARGET, **FIELDS, "organizer": ADDRESS, "task": IDENTITY}, (*TARGET, "title", "start", "end", "task")),
    WRITES[1]: {**schema({**VERSION, "task": IDENTITY, "changes": {**schema(FIELDS), "minProperties": 1}}, VERSION),
                "anyOf": [{"required": ["task"]}, {"required": ["changes"]}]},
    WRITES[2]: schema(VERSION, VERSION),
    WRITES[3]: schema({**VERSION, "response": {"enum": ["accepted", "declined", "tentative"]},
                      "attendee": ADDRESS}, (*VERSION, "response", "attendee")),
    invite.INVITE: INVITE,
}


def refused(error):
    """Whether this failure of a sent create says the provider made nothing: an HTTP 4xx, or a refusal by the adapter.
    Anything else (no answer, HTTP 5xx, a failed read-back, an unexpected exception) leaves the result unknown."""
    if not isinstance(error, DomainError) or getattr(error, "accepted", False):
        return False
    status = getattr(error, "status", None)
    if status is not None:
        return 400 <= status < 500
    return error.code in ("validation_error", "idempotency_conflict")


def deleted(result):
    """Whether the event a create found or was answered with has been deleted since. A verification that finds one makes
    a new event under this call's own key; a call whose request key already names it is refused (``deleted_refusal``)."""
    return result.get("event", {}).get("status") == "cancelled"


def deleted_refusal():
    return DomainError("idempotency_conflict", "This create made an event that was later deleted. Use a new idempotency "
                                               "key to create it again.")


class CalendarOperations:
    def __init__(self, runtime, *, config=None, transport=None, providers=None, connections=None, sends_invitations=None):
        """``providers`` maps a connection ``provider`` name to its adapter class: the selected extensions' calendar
        providers (``google``, ``fastmail``). A name no selected extension supplies, or one whose extension is not ready, is
        ``provider_unavailable``. ``connections`` maps a provider name to a function returning the connections that
        extension holds itself (the Google key), as ``{connection_id: config}``; an entry of the same name in
        ``calendar.json`` wins."""
        self.runtime, self.config_override, self.transport = runtime, config, transport
        # Kept as given, not copied: a selection's maps are read at each use, so an extension that is not ready gives nothing.
        self.providers = providers if providers is not None else {}
        self.connections = connections if connections is not None else {}
        self.sends_invitations = sends_invitations if sends_invitations is not None else {}
        self.outcomes = {}
        self.unrecorded = {}  # approved creates whose attempt ``invite_failed`` writes if the application is rolled back
        self.notes = {}  # warnings ``external`` found for the result ``apply`` returns
        self.lock = threading.Lock()

    def access(self, ctx, uow):
        if ctx.project_id or CAPABILITY not in ctx.global_capabilities:
            raise DomainError("forbidden", "Calendar tools require the Global calendar grant")
        # One calendar call checks this up to twice per unit (prepare and validate_targets, then validate_targets and
        # apply), and nothing in those units writes between the checks. A grant is kept for the rest of its unit while
        # the connection has changed no row since (SQLite counts a statement's rows once it has finished); any such
        # write, in any table, makes the next check read again. A refusal is never kept.
        memo = getattr(uow, "memo", None)
        changes = getattr(uow.connection, "total_changes", None)
        key = ("calendar_access", id(self), ctx.principal_kind, ctx.principal_id)
        if memo is not None and changes is not None and memo.get(key) == changes:
            return
        self._grant(ctx, uow)
        if memo is not None and changes is not None:
            memo[key] = changes

    def _grant(self, ctx, uow):
        installation = uow.repository("installation").get("service") or {}
        if ctx.principal_kind == "human" and installation.get("owner_principal_id") == ctx.principal_id:
            return
        if ctx.principal_kind == "agent":
            profile, _ = self.runtime.resolver.profile(ctx.principal, connection=uow.connection)
            from qorqut.management import ManagementService
            coordinator = profile.data["role"]["id"] == "ordubashy" and ManagementService._coordinator(uow) == ctx.principal_id
            if (profile.data["status"] == "active"
                    and (coordinator or is_session(uow.connection, ctx.principal_id))):
                return
        raise DomainError("forbidden", "Private calendars belong to the owner, configured Ordubashy and sessions started with the calendar toolkit")

    def register(self):
        descriptions = {
            READS[0]: "List connected calendars and organizer addresses. Credentials are never returned.",
            READS[1]: "Read current events in a date range from one calendar, including recurring occurrences and invitation response status. A linked event shows its Task.",
            READS[2]: "Read one current event, including its revision. A linked event shows its Task. Use a series_id to read a recurring master before editing the series.",
            WRITES[0]: "Create an event immediately. The required task is the Task id for this event: reading the event later shows its Task, so the Task's decisions and facts are at hand. Supports recurrence, popup reminders, and Google Meet on Google events. An event with guests other than the owner is held for the owner: call calendar_event_invite.",
            WRITES[1]: "Edit supplied fields immediately; other fields are preserved. Optional task replaces the linked Task; a task-only update reads the event but does not change it at the provider. Use a master ID to edit the whole series. A change to an event that has guests other than the owner is held for the owner: call calendar_event_invite.",
            WRITES[2]: "Delete an event immediately. A master ID deletes the series. Deleting an event that has guests other than the owner is held for the owner: call calendar_event_invite.",
            WRITES[3]: "Accept, decline or tentatively respond to an invitation as a configured attendee; the provider sends the RSVP.",
        }
        for name in (*READS, *WRITES):
            common = dict(supports_signoff=False, scope_kinds={"global"}, exposure={"mcp", "dashboard"},
                          global_capability=CAPABILITY, resolve_namespace=lambda c, a: "global",
                          description=descriptions[name])
            if name in READS:
                descriptor = OperationDescriptor(name, SCHEMAS[name], effect_kind="read", external_read=True,
                    read=lambda c, a, o, u, op=name: self.read(c, a, u, op),
                    read_outside=lambda c, a, o, op=name: self.read_outside(c, a, op), **common)
            else:
                descriptor = OperationDescriptor(name, SCHEMAS[name], effect_kind="compound",
                    prepare=lambda c, a, o, u, op=name: self.prepare(c, a, o, u, op),
                    external=self.external, apply=self.apply,
                    validate_targets=self.validate_targets,
                    replay_validator=lambda c, a, r, u: self.access(c, u), **common)
            self.runtime.registry.register(descriptor)
        # The one held tool (owner ruling 7): a change that tells other people about an event is proposed to the owner
        # and makes its provider call only after his approval. It declares its own standing mode, so an agent is offered
        # it and needs no role file to name it; the four direct tools refuse the same change with one fixed message.
        self.runtime.registry.register(OperationDescriptor(
            invite.INVITE, SCHEMAS[invite.INVITE], effect_kind="compound", supports_signoff=True,
            scope_kinds={"global"}, exposure={"mcp"}, global_capability=CAPABILITY, default_mode="signoff",
            resolve_namespace=lambda c, a: "global",
            description=("Create, change or cancel an event that invites other people, on any calendar connection. The "
                         "owner approves the exact event, time and people first; nothing is sent to anyone before that. "
                         "After approval the result's invitations field says whether the guests were told: sent true "
                         "means the provider sent it; sent null means it is not confirmed (read its note). A change that "
                         "invites nobody else belongs to the direct calendar tools. On create, task is the required Task "
                         "id: reading the event later shows its Task, so the Task's decisions and facts are at hand. On "
                         "edit, optional task replaces the linked Task alongside event changes."),
            prepare=self.prepare_invite, apply=self.apply_invite, apply_failed=self.invite_failed,
            validate_targets=self.validate_targets,
            replay_validator=lambda c, a, r, u: self.access(c, u)))
        return self

    def config(self):
        if self.config_override is not None:
            return self.config_override
        found = self.file_connections()
        for held in self.connections.values():
            for name, value in held().items():
                found.setdefault(name, value)
        return found

    def file_connections(self):
        path = Path(os.environ.get("QORQUT_CALENDAR_CONFIG", self.runtime.workspace / "config/calendar.json"))
        if not path.exists():
            return {}
        try:
            # A link at the name is followed, as reading the file follows it; the file it reaches is what is checked.
            resolved = Path(os.path.realpath(path))
            if not private_files.is_private(private_files.stat_entry(resolved.parent, resolved.name)):
                raise ValueError("permissions")
            value = json.loads(path.read_text())
            if not isinstance(value, dict) or not isinstance(value.get("connections", {}), dict):
                raise ValueError("shape")
            return value.get("connections", {})
        except (OSError, ValueError):
            raise DomainError("invalid_configuration", "Calendar configuration must be valid private JSON (chmod 600)") from None

    def provider(self, connection_id, config=None):
        """The adapter for one connection; ``config`` is the connection table when the caller has already read it."""
        config = self.config().get(connection_id) if config is None else config.get(connection_id)
        if not config:
            raise DomainError("not_found", "Calendar connection is not configured")
        name = config.get("provider")
        provider = self.providers.get(name) if isinstance(name, str) else None
        if not provider:
            # A connection type no selected extension supplies is unavailable on this host, never an import or startup error.
            label = name[:40] if isinstance(name, str) and name.isidentifier() else "configured"
            raise DomainError("provider_unavailable", f"The {label} calendar provider is not installed on this host")
        return provider(connection_id, config, transport=self.transport)

    def task(self, ctx, identity, uow):
        """Find and authorize the Task in its own scope using the ordinary Task lookup and reference reader."""
        tasks = SimpleNamespace(application=self.runtime.application)
        identity, places = TaskLookup(tasks).find(ctx, uow, identity)
        if not places:
            raise DomainError("not_found", "Task does not exist or is unavailable")
        try:
            return task_links.resolve(tasks, ctx, {"project_id": places[0]["project_id"], "task_id": identity}, uow)
        except DomainError as error:
            if error.code in task_links.HIDDEN:
                raise DomainError("not_found", "Task does not exist or is unavailable") from None
            raise

    def validate_targets(self, ctx, plan, uow):
        self.access(ctx, uow)
        if "task" in plan.arguments:
            self.task(ctx, plan.arguments["task"], uow)

    def annotate(self, ctx, args, result, uow, operation):
        if operation == READS[0]:
            return result
        events = result["events"] if operation == READS[1] else [result["event"]]
        tasks = {}
        for event in events:
            event_id = event.get("id") or event.get("event_id") or args.get("event_id")
            identities = tuple(dict.fromkeys(identity for identity in (event_id, event.get("series_id")) if identity))
            row = None
            for identity in identities:
                row = uow.connection.execute(
                    "SELECT task_id FROM calendar_event_tasks WHERE connection_id=? AND calendar_id=? AND event_id=?",
                    (args["connection_id"], args["calendar_id"], identity)).fetchone()
                if row:
                    break
            if row:
                identity = row["task_id"]
                if identity not in tasks:
                    try:
                        task = self.task(ctx, identity, uow)
                        tasks[identity] = {"id": task["id"], "title": task["title"]}
                    except DomainError as error:
                        if error.code != "not_found":
                            raise
                        tasks[identity] = {"id": identity}
                event["task"] = tasks[identity]
        return result

    def close(self, ctx, args, operation, result, uow, *, warnings=()):
        """Apply the event's Task link; a deleted or cancelled event also names what its Task still owes."""
        closed = []
        if operation == WRITES[2]:
            row = uow.connection.execute(
                "SELECT task_id FROM calendar_event_tasks WHERE connection_id=? AND calendar_id=? AND event_id=?",
                (args["connection_id"], args["calendar_id"], args["event_id"])).fetchone()
            if row:  # read before ``link`` deletes it
                tasks = SimpleNamespace(application=self.runtime.application)
                identity, places = TaskLookup(tasks).find(ctx, uow, row["task_id"])
                closed = [(place["project_id"], identity) for place in places]
        self.link(ctx, args, operation, result, uow)
        return OperationResult.ok(
            result, warnings=(*open_outcome_warnings(self.runtime.application, ctx, closed, uow), *warnings))

    def link(self, ctx, args, operation, result, uow):
        if operation == WRITES[2]:
            uow.connection.execute("DELETE FROM calendar_event_tasks WHERE connection_id=? AND calendar_id=? AND event_id=?",
                                   (args["connection_id"], args["calendar_id"], args["event_id"]))
        elif operation in (WRITES[0], WRITES[1]) and "task" in args:
            task = self.task(ctx, args["task"], uow)
            event = result.get("event", {})
            event_id = (event.get("id") or event.get("event_id")) if operation == WRITES[0] else args["event_id"]
            if not event_id:
                raise DomainError("calendar_provider_error", "Calendar provider returned no event id")
            uow.connection.execute(
                "INSERT INTO calendar_event_tasks(connection_id,calendar_id,event_id,task_id,created_by,created_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(connection_id,calendar_id,event_id) DO UPDATE SET "
                "task_id=excluded.task_id,created_by=excluded.created_by,created_at=excluded.created_at",
                (args["connection_id"], args["calendar_id"], event_id, task["id"], ctx.principal_id, timestamp()))
            if operation == WRITES[1] and "changes" not in args:
                event["task"] = {"id": task["id"], "title": task["title"]}

    def read(self, ctx, args, uow, operation):
        self.access(ctx, uow)
        if operation == READS[0]:
            calendars, errors = [], []
            for identity in self.config():
                try:
                    with self.provider(identity) as provider:
                        calendars.extend(provider.calendars())
                except DomainError as exc:
                    errors.append({"connection_id": identity, "code": exc.code, "message": exc.message})
            return {"calendars": calendars, "errors": errors, "configured": bool(self.config())}
        with self.provider(args["connection_id"]) as provider:
            if operation == READS[1]:
                result = provider.events(plain(args))
            else:
                result = {"event": provider.get(args["calendar_id"], args["event_id"])}
        return self.annotate(ctx, args, result, uow, operation)

    def read_outside(self, ctx, args, operation):
        """The same reads as ``read``: the access check alone inside a database unit, then every provider call after it.

        ``_grant`` reads the installation and agent-profile rows, so the check needs a unit. It is closed before a
        provider is asked anything, so a slow provider holds no pooled connection and no read snapshot. The connection
        table is read once for the whole read; within one operation it cannot answer differently than a second read."""
        with self.runtime.database.read() as uow:
            self.access(ctx, uow)
        config = self.config()
        if operation == READS[0]:
            calendars, errors = [], []
            for identity in config:
                try:
                    with self.provider(identity, config) as provider:
                        calendars.extend(provider.calendars())
                except DomainError as exc:
                    errors.append({"connection_id": identity, "code": exc.code, "message": exc.message})
            return {"calendars": calendars, "errors": errors, "configured": bool(config)}
        with self.provider(args["connection_id"], config) as provider:
            if operation == READS[1]:
                result = provider.events(plain(args))
            else:
                result = {"event": provider.get(args["calendar_id"], args["event_id"])}
        with self.runtime.database.read() as uow:
            self.access(ctx, uow)
            return self.annotate(ctx, args, result, uow, operation)

    def prepare(self, ctx, args, options, uow, operation):
        self.access(ctx, uow)
        if "task" in args:
            self.task(ctx, args["task"], uow)
        if operation != WRITES[1] or "changes" in args:
            self.held_change(ctx, operation, args)
        # Reuse the native request key for the provider's create identity.
        key = hashlib.sha256(f"{ctx.principal_id}:{options.idempotency_key}".encode()).hexdigest()
        builder = PlanBuilder(ctx, operation, args, "Calendar change")
        builder.resources.append(PreviewResource("calendar_request", key, "Provider request identity"))
        return builder.build()

    def external(self, ctx, plan):
        if plan.operation_name == WRITES[0]:
            self.outcomes[plan.payload_hash] = self.create_once(ctx, plan)
            return
        with self.lock, self.provider(plan.arguments["connection_id"]) as provider:
            args = plain(plan.arguments)
            if plan.operation_name == WRITES[1] and "changes" not in args:
                event = provider.get(args["calendar_id"], args["event_id"])
                if event.get("revision") != args["revision"]:
                    raise DomainError("revision_conflict", "Read the event again before changing it")
                result = {"event": event}
            else:
                mutation = {name: value for name, value in args.items() if name != "task"}
                result = provider.mutate(plan.operation_name,
                    {**mutation, "request_key": plan.preview["resources"][0]["resource_id"]})
                result = self.invitation_result(plan.operation_name, plan.arguments, result)
            self.outcomes[plan.payload_hash] = result

    def create_once(self, ctx, plan):
        """Create the event, verifying an earlier create of the same content whose result is unknown.

        The attempt is recorded before the provider is asked and settled after it, each in a short unit of its own,
        never under ``self.lock``: ``apply_invite`` takes that lock while it holds the writer."""
        args = plain(plan.arguments)
        mutation = {name: value for name, value in args.items() if name != "task"}
        own = plan.preview["resources"][0]["resource_id"]
        target, content = self.create_identity(mutation)
        self.notes.pop(plan.payload_hash, None)
        while True:
            attempt_id, key = None, own
            try:
                with self.runtime.database.transaction() as uow:
                    earlier = attempts.find_unsettled(uow.connection, CHANNEL, target, content)
                    if earlier is None:
                        task = self.task(ctx, args["task"], uow)
                        identity = attempts.begin(uow.connection, channel=CHANNEL, target=target, operation=WRITES[0],
                                                  request_key=key, content_hash=content, principal_id=ctx.principal_id,
                                                  task_id=task["id"])
                    elif attempts.running(earlier["id"]):
                        raise self.outcome_unknown(earlier["id"])
                    else:
                        identity, key = earlier["id"], earlier["request_key"]
                    attempts.hold(identity)  # before the commit, so no other call can see the row and not see it running
                    attempt_id = identity
                result, found = self.send_create(args["connection_id"], args["calendar_id"],
                                                 {**mutation, "request_key": key}, attempt_id, verify=earlier is not None)
            finally:
                if attempt_id is not None:
                    attempts.release(attempt_id)
            if not deleted(result):
                return self.invitation_result(WRITES[0], args, result)
            if not found or key == own:
                raise deleted_refusal()
            # The earlier create landed and is settled; this call is now an ordinary new one.
            self.notes[plan.payload_hash] = (DELETED_BEFORE,)

    @staticmethod
    def create_identity(args):
        """The attempt record's ``(target, content_hash)`` of a create: the connection, calendar and every event field."""
        return (json.dumps([args["connection_id"], args["calendar_id"]]),
                hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest())

    def send_create(self, connection_id, calendar_id, mutation, attempt_id, *, verify):
        """The provider half of ``create_once``: with ``verify``, read the earlier create first and send only when the
        provider says it made nothing. Leaves the attempt succeeded, failed or unknown. Returns the result and whether it
        is the earlier event, found rather than made now."""
        result, sending = None, False
        try:
            with self.lock, self.provider(connection_id) as provider:
                if verify:
                    try:
                        result = {"event": provider.find_created(calendar_id, mutation["request_key"])}
                    except DomainError as error:
                        if error.code != "not_found":
                            raise
                if result is None:
                    sending = True
                    result = provider.mutate(WRITES[0], mutation)
        except BaseException as error:
            unread = verify and not sending
            with self.runtime.database.transaction() as uow:
                if unread or (sending and not refused(error)):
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
        """Add the provider's invitation behavior to a calendar change result when it applies."""
        if operation not in DELIVERS:
            return result
        config = self.config()[args["connection_id"]]
        attendees = invite.people(result.get("event", {}).get("attendees"))
        if operation != "calendar_event_delete" and not invite.others(attendees, invite.addresses(config)):
            return result
        # A provider absent from the map says nothing: None, never "sent nothing".
        sent = self.sends_invitations.get(config.get("provider"))
        if operation == "calendar_event_delete" and sent is None:
            return {**result, "invitations": {"sent": None, "note": CANCELLATION}}
        # What the provider reported per guest beats what it declares: a Fastmail-own calendar records each delivery.
        guests = self.reported_guests(result, invite.addresses(config))
        if guests:
            if set(guests.values()) == {"sent"}:
                return {**result, "invitations": {"sent": True}}
            failed = "failed" in guests.values()
            return {**result, "invitations": {"sent": False if failed else None, "guests": guests,
                                              "note": DELIVERY_FAILED if failed else DELIVERY_PENDING}}
        if sent is None:
            invitations = {"sent": None, "note": UNCONFIRMED}
        else:
            invitations = {"sent": sent}
            if not sent:
                invitations["note"] = NOTE
        return {**result, "invitations": invitations}

    @staticmethod
    def reported_guests(result, own):
        """Each other-than-owner attendee's reported ``delivery``, or nothing when the provider reported none."""
        rows = result.get("event", {}).get("attendees") or ()
        return {str(row.get("email", "")).strip().lower(): row["delivery"]
                for row in rows if isinstance(row, dict) and row.get("delivery")
                and str(row.get("email", "")).strip().lower() not in own}

    # -- the invite Signoff (owner ruling 7) ------------------------------------------------------------------------
    def refuses(self, provider):
        """Whether this provider can refuse a guest-facing change at all (the base answers None, so it never does).

        No network work for a provider that cannot refuse: it is neither asked nor opened to ask."""
        question = getattr(type(provider), "guest_changes", None)
        return question is not None and question is not Provider.guest_changes

    def held_change(self, ctx, operation, args):
        """Refuse an agent's change that tells other people about an event: that change belongs to the held tool.

        The owner's own dashboard actions are never held, a connection with no provider has no held rule either, and
        ``calendar_event_respond`` never counts. The event's current attendees are read from the provider, because who is
        on the event decides it, not only who this call names. A calendar whose guests another provider invites (Fastmail
        syncing a Google calendar) refuses the change before any Signoff: it is made on that other connection."""
        action = DELIVERS.get(operation)
        if action is None or ctx.principal_kind != "agent":
            return
        config = self.config().get(args["connection_id"])
        if not invite.held(config):
            return
        own, current, elsewhere = invite.addresses(config), None, None
        if action == "create":
            if not invite.invites(action, args, current, own):
                return
            provider = self.provider(args["connection_id"])
            if self.refuses(provider):
                with provider:
                    elsewhere = provider.guest_changes(args["calendar_id"])
        else:
            # One connection decides both facts: who is on the event now, and whether this calendar invites at all.
            with self.provider(args["connection_id"]) as provider:
                current = provider.get(args["calendar_id"], args["event_id"])
                if not invite.invites(action, args, current, own):
                    return
                if self.refuses(provider):
                    elsewhere = provider.guest_changes(args["calendar_id"])
        if elsewhere:
            raise DomainError("calendar_guests_elsewhere", elsewhere)
        raise DomainError("invite_signoff_required", invite.HELD)

    def invite_shape(self, action, args):
        """One held tool, three shapes: say plainly what this action needs and what belongs to another one."""
        needed, absent = SHAPES[action]
        missing = [name for name in needed if name not in args]
        if missing:
            raise DomainError("validation_error", f"A calendar_event_invite {action} needs {', '.join(missing)}")
        extra = [name for name in absent if name in args]
        if extra:
            raise DomainError("validation_error",
                              f"A calendar_event_invite {action} takes no {', '.join(extra)}")
        if action == "edit" and "changes" not in args and "task" not in args:
            raise DomainError("validation_error", "A calendar_event_invite edit needs changes")

    def prepare_invite(self, ctx, args, options, uow):
        """Stage the exact change the owner decides on, with the card he decides it from."""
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
        if action == "edit" and "changes" not in args:
            raise DomainError("no_invitation", invite.ALONE.format(tool=invite.TOOLS[action]))
        own, current, elsewhere = invite.addresses(config), None, None
        if action == "create":
            invited = invite.invites(action, args, current, own)
            if invited:
                provider = self.provider(args["connection_id"])
                if self.refuses(provider):
                    with provider:
                        elsewhere = provider.guest_changes(args["calendar_id"])
        else:
            # The same connection that reads the current event says whether this calendar invites its guests itself.
            with self.provider(args["connection_id"]) as provider:
                current = provider.get(args["calendar_id"], args["event_id"])
                invited = invite.invites(action, args, current, own)
                if invited and self.refuses(provider):
                    elsewhere = provider.guest_changes(args["calendar_id"])
        if elsewhere:
            raise DomainError("calendar_guests_elsewhere", elsewhere)
        if not invited:
            raise DomainError("no_invitation", invite.ALONE.format(tool=invite.TOOLS[action]))
        key = hashlib.sha256(f"{ctx.principal_id}:{options.idempotency_key}".encode()).hexdigest()
        builder = PlanBuilder(ctx, invite.INVITE, args, invite.TITLES[action])
        builder.resources.append(PreviewResource("calendar_request", key, "Provider request identity"))
        event = PreviewResource("calendar_invite", key, "Event invitation")
        builder.resources.append(event)
        builder.previews.append(StructuredPreview(
            event, tuple(FieldChange(*field) for field in invite.card(action, args, current, own))))
        return builder.build()

    def apply_invite(self, ctx, plan, uow):
        """The owner approved it: make the same provider call the direct tools make, once, with the frozen request key.

        This runs inside the applying transaction, so the provider call holds the write lock for its own timeout (30 s).
        The engine forbids a provider phase on a Signoff-capable operation (registry.py:139-140), so a held calendar
        change cannot use ``external``; a durable job for it is the wider change lane F2 needs (see its report)."""
        self.access(ctx, uow)
        args = plain(plan.arguments)
        key = next(resource["resource_id"] for resource in plan.preview["resources"]
                   if resource["resource_type"] == "calendar_request")
        operation, mutation = invite.mutation(args["action"], args)
        warnings = ()
        if args["action"] == "create":
            result, warnings = self.create_invited(ctx, plan, args, mutation, key, uow)
        else:
            with self.lock, self.provider(args["connection_id"]) as provider:
                result = provider.mutate(operation, {**mutation, "request_key": key})
        result = self.invitation_result(operation, args, result)
        return self.close(ctx, args, operation, result, uow, warnings=warnings)

    def create_invited(self, ctx, plan, args, mutation, key, uow):
        """``create_once`` inside the applying transaction. A success is recorded in that transaction; what a rollback
        would lose is kept in ``self.unrecorded`` for ``invite_failed``. Returns the result and its warnings."""
        self.unrecorded.pop(plan.payload_hash, None)
        target, content = self.create_identity({**mutation, "connection_id": args["connection_id"]})
        own, warnings = key, ()
        landed = None  # an earlier attempt whose event was since deleted: (id, event id), settled even on a rollback
        while True:
            earlier = attempts.find_unsettled(uow.connection, CHANNEL, target, content)
            if earlier and attempts.running(earlier["id"]):
                raise self.outcome_unknown(earlier["id"])
            key = earlier["request_key"] if earlier else own
            record = {"channel": CHANNEL, "target": target, "operation": WRITES[0], "request_key": key,
                      "content_hash": content, "principal_id": ctx.principal_id,
                      "task_id": self.task(ctx, args["task"], uow)["id"]}
            attempt_id = earlier["id"] if earlier else attempts.begin(uow.connection, **record)
            # A row this transaction began is gone after a rollback; an earlier one is still there.
            kept = earlier["id"] if earlier else None
            result, sending = None, False
            try:
                with self.lock, self.provider(args["connection_id"]) as provider:
                    if earlier:
                        try:
                            result = {"event": provider.find_created(args["calendar_id"], key)}
                        except DomainError as error:
                            if error.code != "not_found":
                                raise
                    if result is None:
                        sending = True
                        result = provider.mutate(WRITES[0], {**mutation, "request_key": key})
            except Exception as error:
                unread = earlier is not None and not sending
                if unread or sending:
                    state = "failed" if sending and refused(error) else "unknown"
                    self.unrecorded[plan.payload_hash] = (kept, record, state, None, landed)
                if unread:
                    raise self.outcome_unknown(kept) from None
                raise
            event_id = result.get("event", {}).get("id")
            attempts.settle(uow.connection, attempt_id, "succeeded", event_id)
            if deleted(result):
                if sending or key == own:
                    self.unrecorded[plan.payload_hash] = (kept, record, "succeeded", event_id, landed)
                    raise deleted_refusal()
                landed, warnings = (attempt_id, event_id), (DELETED_BEFORE,)
                continue
            # The event exists: if anything after this rolls the application back, the next identical create verifies it.
            self.unrecorded[plan.payload_hash] = (kept, record, "unknown", None, landed)
            return result, warnings

    def invite_failed(self, ctx, plan, error, uow):
        """Write the attempt of an approved create whose application was rolled back after the provider was asked.
        True when it is left unknown: the event may exist."""
        found = self.unrecorded.pop(plan.payload_hash, None)
        if found is None:
            return
        attempt_id, record, state, event_id, landed = found
        if landed:
            attempts.settle(uow.connection, landed[0], "succeeded", landed[1])
        attempt_id = attempt_id or attempts.begin(uow.connection, **record)
        if state != "unknown":
            attempts.settle(uow.connection, attempt_id, state, event_id)
            return False
        attempts.mark_unknown(uow.connection, attempt_id)
        return True
