"""Small native calendar surface shared by Ordubashy and the owner dashboard."""

from qorqut_agentic.behavior.tool_help import text as instruction_text

import hashlib
import json
import os
from pathlib import Path
import threading

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.contracts import DomainError, FieldChange, PreviewResource, StructuredPreview, plain
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut.agents.worker_access import is_worker
from qorqut_system import private_files

from . import invite

CAPABILITY = "manage_calendar"
READS = ("calendar_calendars_list", "calendar_events_list", "calendar_event_get")
WRITES = ("calendar_event_create", "calendar_event_update", "calendar_event_delete", "calendar_event_respond")
# The direct tools the invite Signoff stands in for, by the change they make (``calendar_event_respond`` never counts).
DELIVERS = {tool: action for action, tool in invite.TOOLS.items()}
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
INVITE = schema({**TARGET, "action": {"enum": list(invite.ACTIONS)}, **FIELDS, "organizer": ADDRESS,
                 "event_id": ID, "revision": ID, "changes": {**schema(FIELDS), "minProperties": 1}},
                (*TARGET, "action"))
# Per action: the fields it needs, and the fields that belong to another action of the same tool.
SHAPES = {
    "create": (("title", "start", "end"), ("event_id", "revision", "changes")),
    "edit": (("event_id", "revision", "changes"), (*FIELDS, "organizer")),
    "cancel": (("event_id", "revision"), (*FIELDS, "organizer", "changes")),
}
SCHEMAS = {
    READS[0]: schema(),
    READS[1]: schema({**TARGET, "start": TIME, "end": TIME,
                     "cursor": ID, "limit": {"type": "integer", "minimum": 1, "maximum": 200}},
                    (*TARGET, "start", "end")),
    READS[2]: schema(EVENT, EVENT),
    WRITES[0]: schema({**TARGET, **FIELDS, "organizer": ADDRESS}, (*TARGET, "title", "start", "end")),
    WRITES[1]: schema({**VERSION, "changes": {**schema(FIELDS), "minProperties": 1}}, (*VERSION, "changes")),
    WRITES[2]: schema(VERSION, VERSION),
    WRITES[3]: schema({**VERSION, "response": {"enum": ["accepted", "declined", "tentative"]},
                      "attendee": ADDRESS}, (*VERSION, "response", "attendee")),
    invite.INVITE: INVITE,
}


class CalendarOperations:
    def __init__(self, runtime, *, config=None, transport=None, providers=None, connections=None, sends_invitations=None):
        """``providers`` maps a connection ``provider`` name to its adapter class: the selected extensions' calendar
        providers (``google``, ``fastmail``). A name no selected extension supplies is ``provider_unavailable``.
        ``connections`` maps a provider name to a function returning the connections that extension holds itself (the
        Google key), as ``{connection_id: config}``; an entry of the same name in ``calendar.json`` wins."""
        self.runtime, self.config_override, self.transport = runtime, config, transport
        self.providers = dict(providers or {})
        self.connections = dict(connections or {})
        self.sends_invitations = dict(sends_invitations or {})
        self.outcomes = {}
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
                    and (coordinator or is_worker(uow.connection, ctx.principal_id))):
                return
        raise DomainError("forbidden", "Private calendars belong to the owner, configured Ordubashy and granted global workers")

    def register(self):
        descriptions = {
            READS[0]: "List connected calendars and organizer addresses. Credentials are never returned.",
            READS[1]: "Read current events in a date range from one calendar, including recurring occurrences and invitation response status.",
            READS[2]: "Read one current event, including its revision. Use a series_id to read a recurring master before editing the series.",
            WRITES[0]: "Create an event immediately. Whether guests are told depends on the calendar connection: the result's invitations field says if this connection sent them. Supports recurrence, popup reminders, and Google Meet on Google events. A Google event with guests is held for the owner: call calendar_event_invite.",
            WRITES[1]: "Edit supplied fields immediately; other fields are preserved. Guests hear of the change only when the result's invitations field says this connection sent it. Use a master ID to edit the whole series. A Google event with guests is held for the owner: call calendar_event_invite.",
            WRITES[2]: "Delete an event immediately. Guests hear of the cancellation only when the result's invitations field says this connection sent it. A master ID deletes the series. A Google event with guests is held for the owner: call calendar_event_invite.",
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
                    validate_targets=lambda c, p, u: self.access(c, u),
                    replay_validator=lambda c, a, r, u: self.access(c, u), **common)
            self.runtime.registry.register(descriptor)
        # The one held tool (owner ruling 7): a change that tells other people about an event is proposed to the owner
        # and makes its provider call only after his approval. It declares its own standing mode, so an agent is offered
        # it and needs no role file to name it; the four direct tools refuse the same change with one fixed message.
        self.runtime.registry.register(OperationDescriptor(
            invite.INVITE, SCHEMAS[invite.INVITE], effect_kind="compound", supports_signoff=True,
            scope_kinds={"global"}, exposure={"mcp"}, global_capability=CAPABILITY, default_mode="signoff",
            resolve_namespace=lambda c, a: "global",
            description=("Create, change or cancel an event that invites other people. The owner approves the exact "
                         "event, time and people first; nothing is sent to anyone before that. A change that invites "
                         "nobody else belongs to the direct calendar tools."),
            prepare=self.prepare_invite, apply=self.apply_invite,
            validate_targets=lambda c, p, u: self.access(c, u),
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
                return provider.events(plain(args))
            return {"event": provider.get(args["calendar_id"], args["event_id"])}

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
                return provider.events(plain(args))
            return {"event": provider.get(args["calendar_id"], args["event_id"])}

    def prepare(self, ctx, args, options, uow, operation):
        self.access(ctx, uow)
        self.held_change(ctx, operation, args)
        # Reuse the native request key for the provider's create identity.
        key = hashlib.sha256(f"{ctx.principal_id}:{options.idempotency_key}".encode()).hexdigest()
        builder = PlanBuilder(ctx, operation, args, "Calendar change")
        builder.resources.append(PreviewResource("calendar_request", key, "Provider request identity"))
        return builder.build()

    def external(self, ctx, plan):
        with self.lock, self.provider(plan.arguments["connection_id"]) as provider:
            result = provider.mutate(plan.operation_name,
                {**plain(plan.arguments), "request_key": plan.preview["resources"][0]["resource_id"]})
            self.outcomes[plan.payload_hash] = self.invitation_result(plan.operation_name, plan.arguments, result)

    def apply(self, ctx, plan, uow):
        self.access(ctx, uow)
        return self.outcomes.pop(plan.payload_hash)

    def invitation_result(self, operation, args, result):
        """Add the provider's invitation behavior to a calendar change result when it applies."""
        if operation not in DELIVERS:
            return result
        config = self.config()[args["connection_id"]]
        attendees = invite.people(result.get("event", {}).get("attendees"))
        if operation != "calendar_event_delete" and not invite.others(attendees, invite.addresses(config)):
            return result
        sent = self.sends_invitations.get(config.get("provider"), False)
        invitations = {"sent": sent}
        if not sent:
            invitations["note"] = ("This calendar connection only saves guests on the event. It sent them nothing: "
                                   "give them the details yourself, with the owner's approval.")
        return {**result, "invitations": invitations}

    # -- the invite Signoff (owner ruling 7) ------------------------------------------------------------------------
    def held_change(self, ctx, operation, args):
        """Refuse an agent's change that tells other people about an event: that change belongs to the held tool.

        The owner's own dashboard actions are never held, a provider without the rule runs as it does today, and
        ``calendar_event_respond`` never counts. The event's current attendees are read from the provider, because who is
        on the event decides it, not only who this call names."""
        action = DELIVERS.get(operation)
        if action is None or ctx.principal_kind != "agent":
            return
        config = self.config().get(args["connection_id"])
        if not invite.held(config):
            return
        current = None
        if action != "create":
            with self.provider(args["connection_id"]) as provider:
                current = provider.get(args["calendar_id"], args["event_id"])
        if invite.invites(action, args, current, invite.addresses(config)):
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
        own, current = invite.addresses(config), None
        if action != "create":
            with self.provider(args["connection_id"]) as provider:
                current = provider.get(args["calendar_id"], args["event_id"])
        if not invite.invites(action, args, current, own):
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
        with self.lock, self.provider(args["connection_id"]) as provider:
            result = provider.mutate(operation, {**mutation, "request_key": key})
            return self.invitation_result(operation, args, result)
