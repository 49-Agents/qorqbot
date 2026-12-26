import asyncio
from contextlib import aclosing
from datetime import date
from functools import cached_property, partial
import json
import logging
import queue
import re
import threading
import time
from types import MappingProxyType
from urllib.parse import quote
import uuid
import zlib

import anyio
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response, StreamingResponse

from qorqut.storage import backup_notices
from qorqut_agentic.files import WALKED
from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError, InvocationOptions, OperationResult, canonical_hash, new_id
from qorqut_operations.project_lifecycle import owner_may_act
from qorqut_operations.records.locate import RecordLookup
from qorqut_operations.storage.database import REQUEST_TIMING, RequestTiming
from qorqut_operations.storage.repositories import decode_row

from . import views as view_stream
from .auth import AuthenticatedPrincipal
from .call_timing import run_sync as in_worker
from .mcp import own_project, split_options
from .results import PAUSE, failure, response
from .shared import Shared, Wake
from .start import OF_AGENT, PARTS, Parts, asked, part_request

logger = logging.getLogger(__name__)
# Set by the service when it stops: every event stream ends at its next turn.
STOPPING = threading.Event()
NO_STORE = {"Cache-Control": "no-store"}
JSON_LIMIT = 2 * 1024 * 1024
# Of zlib, for a compressed event stream: about 74 KB for each connection. The window reaches back over the ids of the message
# before, which makes a new Signoff ten times smaller or more.
STREAM_LEVEL, STREAM_WINDOW, STREAM_MEMORY = 6, 14, 3
UUID_TEXT = re.compile("[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")

GLOBAL_TABLE_ROUTES = frozenset({
    "tables_list", "tables_get", "tables_rows_list", "tables_history", "tables_create", "tables_update",
    "tables_rows_write", "tables_history_retry", "tables_archive", "tables_thread_get", "tables_comment",
    "tables_follow", "crm_entries_list", "crm_entries_add", "crm_entries_update", "crm_entries_remove"})
# On-call runs its operations by these same sets and scope rules.
ROOT_OPERATION_ROUTES = frozenset({
    "document_history_get", "files_link", "management_coordinator_set", "management_list", "management_get",
    "management_resolve", "dashboard_summary_get", "global_progress_get", "records_health", "records_reconcile",
    "documents_health", "conversation_history_search", "conversation_history_get", "work_review_get", "costs_overview",
    "agent_context_get", "actions_record", "actions_list", "actions_get", "actions_correct", "actions_withdraw",
    "actions_config_get", "actions_thread_get", "actions_follow", "actions_comment", "tags_list", "tags_create",
    "calendar_calendars_list", "calendar_events_list", "calendar_event_get", "calendar_event_create",
    "calendar_event_update", "calendar_event_delete", "calendar_event_respond", "crm_activity_list",
    "crm_activity_record", "focus_get", "focus_present", "focus_edit", "focus_move", "focus_set_archived",
    "focus_reply", "signoffs_comment", "signoffs_notes_list", "signoffs_input_create", "signoffs_input_cancel",
    "signoffs_source_link", "signoffs_source_unlink", "attention_get", "attention_add", "attention_remove", "todo_get",
    "todo_add", "todo_remove", "workers_list", "workspace_types", "workspace_get", "timeline_view", "jobs_get",
    "owner_conversation_get", "owner_conversation_send", "owner_conversation_mark_read", "owner_conversations_list",
    "owner_conversation_related", "owner_conversation_peers", "project_create", "project_move", "project_record_get",
    "project_items_list", "project_items_candidates", "project_item_get", "project_items_link", "project_items_unlink",
    "tasks_move_targets", "tasks_move_to_project_preview", "tasks_move_to_project", "tables_move_to_project_preview",
    "tables_move_to_project", "notes_move_to_project_preview", "notes_move_to_project", "notes_get", "notes_register",
    "relationship_roles_list", "relationships_list", "relationships_get", "relationships_create",
    "relationships_update", "relationships_remove", "context_items_list", "context_items_get", "tasks_thread_get",
    "tasks_follow", "tasks_list", "tasks_get", "tasks_notes_list", "tasks_associated_records", "tasks_records_list",
    "tasks_create", "tasks_update", "tasks_assign", "tasks_comment", "tasks_complete", "tasks_config_get",
    "tasks_config_update", "assignees_list", "agents_activity_list", "agent_work_update", "context_home",
    "context_object", "context_expand", "context_find", "context_changes", "context_overview", "context_upload_map",
    "context_filings", "context_filing_costs", "context_instruct", "context_edit", "context_list", "context_get",
    "context_search", "context_retry", "context_retract", "context_queue_get", "context_queue_retry",
    "context_queue_discard", "experience_run_get", "experience_run_request", "experience_clusters_list",
    "experience_cluster_get", "agentic_delta_proposals_list", "agentic_delta_proposal_get", "workflow_run_request",
    "workflow_run_get", "workflow_runs_list", "workflow_run_cancel", "workflow_step_done", "workflow_step_confirm",
    "workflow_step_skip", "workflow_run_supply", "schedules_session_set", "schedules_tasks_set", "schedules_message_set",
    "schedules_message_snooze", "schedules_message_dismiss", "schedules_run_now", "schedules_pause", "schedules_remove",
    "schedules_list", "schedules_get", "schedules_history", "schedules_script_costs", "schedules_preview",
    "extensions_list", "extensions_switch"})
GLOBAL_MESSAGE_ROUTES = frozenset({"agents_message_send", "agents_messages_list", "agents_message_recipients"})

forbidden = partial(DomainError, "forbidden")
not_found = partial(DomainError, "not_found")
invalid = partial(DomainError, "validation_error")


def owner_context(runtime, principal_id, slug=None):
    """``(context, project row)``; without a slug Global and None."""
    with runtime.database.read() as uow:
        row = project_id = None
        if slug:
            row = uow.connection.execute("SELECT * FROM projects WHERE slug=? AND archived_at IS NULL", (slug,)).fetchone()
            if row is None or not owner_may_act(uow.connection, principal_id, row["id"]):
                raise not_found("Project is not available to this principal")
            project_id = row["id"]
        context = runtime.policy.context_for(principal_id, project_id=project_id, review_project_id=project_id, uow=uow)
    return context, decode_row(row)


def own_project_fields(registry, operation):
    """The ``domain_fields`` of ``split_options``; none for an operation that is not installed."""
    try:
        return ("project_id",) if own_project(registry.get(operation)) else ()
    except DomainError:
        return ()


def record_located(registry, operation):
    """Whether the operation finds the project of the record it names itself."""
    try:
        return isinstance(registry.get(operation).locate_scope, RecordLookup)
    except DomainError:
        return False


def root_domain_fields(registry, operation):
    return ("project_id",) if operation == "workspace_get" else own_project_fields(registry, operation)


def _names_project(options):
    return options.project_id is not None or options.review_project_id is not None


def root_scope(operation, args, options, *, located=False):
    """Refuses what the root route refuses and writes the scope it states into ``args``."""
    selected, elsewhere = options.project_id is not None, args.get("scope", "global") != "global"
    if operation in ROOT_OPERATION_ROUTES:
        if _names_project(options):
            raise forbidden("This endpoint requires Global scope")
        if (operation == "jobs_get" and args.get("scope") != "global"
                or operation == "schedules_history" and args.get("runs") and elsewhere):
            raise forbidden("Global routines and jobs are read with scope=global")
        return
    if operation in GLOBAL_MESSAGE_ROUTES:
        refused, message = selected or elsewhere, "Global message endpoint cannot select a project"
    elif operation in GLOBAL_TABLE_ROUTES:
        refused, message = selected or elsewhere, "Global tables cannot select a project"
    else:
        raise not_found("Operation is not served at Global scope")
    if refused:
        raise forbidden(message)
    if "scope" in args or not located or operation not in GLOBAL_TABLE_ROUTES:
        args["scope"] = "global"


def outcome_scope(args, options, scope):
    """Of ``tasks_outcome_decide``; ``scope`` is "global" or "project"."""
    if _names_project(options) or args.get("scope", scope) != scope:
        raise forbidden("The body cannot change the Task's dashboard scope")
    args["scope"] = scope


def project_scope(operation, args, options, context):
    if options.project_id not in (None, context.project_id):
        raise forbidden("The body cannot change the URL's selected project")
    global_read = operation == "jobs_get" or operation == "schedules_history" and args.get("runs")
    if global_read and args.get("scope") == "global":
        raise forbidden("Global routines and jobs are read from the root route")


class RouteCounters:
    """Per method and route pattern since the process started; only the event loop records, so there is no lock."""

    def __init__(self):
        self._rows = {}

    def record(self, method, pattern, *, total_ms, db_ms, units, byte_count, etag=None):
        row = self._rows.setdefault((pattern, method), {
            "method": method, "pattern": pattern, "count": 0, "total_ms": 0.0, "max_ms": 0.0, "db_ms": 0.0, "units": 0,
            "bytes": 0, "etag_hits": 0, "etag_misses": 0})
        added = {"count": 1, "total_ms": total_ms, "db_ms": db_ms, "units": units, "bytes": byte_count,
                 "etag_hits": etag == "hit", "etag_misses": etag == "miss"}
        for name, amount in added.items():
            row[name] += amount
        row["max_ms"] = max(row["max_ms"], total_ms)

    def snapshot(self):
        return [self._rows[key] for key in sorted(self._rows)]


def check_body_length(request, limit):
    declared = request.headers.get("content-length", "0")
    if not declared.isdecimal():
        raise DomainError("invalid_request", "Content-Length must be a nonnegative integer")
    if int(declared) > limit:
        raise DomainError("payload_too_large", "Request body exceeds its bounded size")


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) < len(pairs):
        raise ValueError("Duplicate JSON key")
    return value


def _refuse_constant(name):
    raise ValueError(name)


async def read_json(request, *, limit=JSON_LIMIT):
    check_body_length(request, limit)
    if request.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
        raise DomainError("invalid_request", "This endpoint requires application/json")
    received = bytearray()
    async for chunk in request.stream():
        received += chunk
        if len(received) > limit:
            raise DomainError("payload_too_large", "Request body exceeds its bounded size")
    try:
        body = json.loads(received, object_pairs_hook=_unique_object, parse_constant=_refuse_constant)
    except ValueError:
        raise DomainError("invalid_json", "Request body must be valid JSON") from None
    if isinstance(body, dict):
        return body
    raise DomainError("invalid_request", "Request body must be an object")


def checked_fields(body, allowed, required=()):
    given = set(body)
    errors = dict.fromkeys(sorted(given.difference(allowed)), "unknown field")
    errors |= dict.fromkeys(sorted(set(required) - given), "required")
    if errors:
        raise invalid("Request fields are invalid", field_errors=errors)


def _revalidation(request, changes, kinds, scope, extra):
    """``(tag, 304 response or None)``, before the read the tag stands for. Without a change feed there is no tag."""
    if changes is None:
        return None, None
    from qorqut.service.changes import ANY_SCOPE
    # The versions restart at zero with the process, so the tag carries the feed's nonce.
    state = {"path": request.url.path, "query": sorted(request.query_params.items()),
             "scope": "any" if scope is ANY_SCOPE else scope,
             "versions": sorted(changes.route_versions(kinds, scope).items()), "nonce": changes.nonce}
    if extra is not None:
        state["extra"] = extra
    tag = f'W/"{canonical_hash(state)}"'
    unchanged = request.headers.get("if-none-match") == tag
    request.scope["qorqut.etag"] = "hit" if unchanged else "miss"
    return tag, Response(status_code=304, headers={"ETag": tag, **NO_STORE}) if unchanged else None


def _tagged(result, tag):
    result.headers.update(NO_STORE)
    if tag is not None:
        result.headers["ETag"] = tag
    return result


def revalidated(request, changes, kinds, scope, produce, extra=None):
    """``extra``: whatever else the read depends on that no kind versions."""
    tag, unchanged = _revalidation(request, changes, kinds, scope, extra)
    return unchanged or _tagged(produce(), tag)


def _screen(request, changes, extra, build):
    """Of the reads that answer a whole screen. ``build`` gives the body and whether the tag may stand for it."""
    tag, unchanged = _revalidation(request, changes, (), None, extra)
    if unchanged:
        return unchanged
    body, settled = build()
    return _tagged(JSONResponse(body), tag if settled else None)


async def revalidated_async(request, changes, kinds, scope, produce, extra=None):
    tag, unchanged = _revalidation(request, changes, kinds, scope, extra)
    return unchanged or _tagged(await produce(), tag)


def same_origin(request, refusal):
    """For the streams: a GET, so the CSRF rule of ``OriginPolicy`` does not see them."""
    if request.headers.get("sec-fetch-site") not in (None, "same-origin"):
        raise DomainError("csrf_required", refusal)


def event_stream(events, request=None):
    """``request``: of a stream to compress, if it accepts that; then each item of ``events`` is a whole message."""
    headers = {**NO_STORE, "X-Accel-Buffering": "no"}
    if request is not None and "gzip" in request.headers.get("accept-encoding", ""):
        events = _gzipped(events)
        headers.update({"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
    return StreamingResponse(events, media_type="text/event-stream", headers=headers)


async def _gzipped(messages):
    """One compressor for the connection, so that a message refers to those before it; the flush leaves nothing of one behind."""
    press = zlib.compressobj(STREAM_LEVEL, zlib.DEFLATED, 16 + STREAM_WINDOW, STREAM_MEMORY)

    def pressed(message):
        return press.compress(message) + press.flush(zlib.Z_SYNC_FLUSH)
    async with aclosing(messages):
        async for message in messages:
            yield pressed(message) if len(message) < 32768 else await in_worker(partial(pressed, message))
    yield press.flush()


async def streaming(request):
    return not STOPPING.is_set() and not await request.is_disconnected()


def _refuse_bearer(request, refusal):
    if request.headers.get("authorization") is not None:
        raise forbidden(refusal)


def _ok(data, request_id=None):
    return response(OperationResult.ok(data, request_id=request_id or new_id()))


def _private(result):
    result.headers["Cache-Control"] = "private, no-store"
    return result


def _path_parts(request):
    return request.path_params.get("path", "").strip("/").split("/")


def _byte_range(header, size):
    """Inclusive ``(start, end)``, () when no byte satisfies the range, None for a header to ignore."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", (header or "").strip())
    if match is None or not any(match.groups()):
        return None
    first, last = match.groups()
    if not first:
        return (max(size - int(last), 0), size - 1) if int(last) and size else ()
    start, end = int(first), min(int(last or size), size - 1)
    if start >= size:
        return ()
    return (start, end) if start <= end else None


class _Visit:
    """One request of the dashboard, past the Origin checks."""

    def __init__(self, api, request, parts, actor, request_id):
        self.api, self.request, self.parts, self.actor, self.request_id = api, request, parts, actor, request_id
        self.runtime = api.runtime
        self.of_owner = False  # whether ``context`` was already found to be the installation owner's

    @cached_property
    def context(self):
        return self.api.context(self.actor)[0]

    @property
    def folder(self):
        return self.runtime.paths.runtime

    async def body(self, limit):
        """None for a read."""
        return await read_json(self.request, limit=limit) if self.request.method == "POST" else None

    async def answer(self, function, *args, **kwargs):
        return _ok(await in_worker(partial(function, *args, **kwargs)), self.request_id)


_PAGES = {}


def _page(bearer, others, *routes):
    """The owner's own setting at each "METHOD... path". The handler answers a call for a worker thread, or a response.

    ``bearer`` refuses every Authorization header, ``others`` everybody but the installation owner (None: no such check)."""
    def register(handler):
        for route in routes:
            *methods, path = route.split()
            _PAGES.update({(method, path): (bearer, others, handler) for method in methods})
        return handler
    return register


@_page("Attention queue is for the owner's dashboard", None, "GET POST root/attention-queue")
async def _attention_queue(visit):
    from qorqut import attention_queue
    runtime, body = visit.runtime, await visit.body(131072)

    def build():
        return attention_queue.queue(runtime, visit.context, body, owner=visit.actor.principal.id)

    def read():
        changes, extra = getattr(runtime, "changes", None), None
        if changes is not None:
            # What the queue reads and no kind versions; the day decides which discarded files it still holds.
            extra = {"sources": attention_queue.queue_version(runtime, changes), "owner": visit.context.principal_id,
                     "today": date.today().isoformat(),
                     "preferences": attention_queue.preferences_state(visit.folder, visit.context.principal_id)}
        return revalidated(visit.request, changes, (), None, lambda: _ok(build(), visit.request_id), extra)
    return build if visit.request.method == "POST" else await in_worker(read)


@_page("The open work is for the owner's dashboard", None, "GET root/work")
async def _work(visit):
    from qorqut import owner_work
    runtime, dashboard, owner = visit.runtime, visit.api.compatibility, visit.actor.principal.id

    def read():
        changes, extra = getattr(runtime, "changes", None), None
        if changes is not None:
            extra = owner_work.version(runtime, dashboard, changes, owner)
        return _screen(visit.request, changes, extra, lambda: owner_work.work(
            runtime, dashboard, owner, visit.request.query_params.get("project")))
    return await in_worker(read)


@_page("The Task view is for the owner's dashboard", None, "GET root/task-view")
async def _task_view(visit):
    from qorqut import owner_task_view
    runtime, owner, query = visit.runtime, visit.actor.principal.id, visit.request.query_params
    if not query.get("task_id"):
        raise invalid("task_id is required")

    def read():
        changes, extra = getattr(runtime, "changes", None), None
        if changes is not None:
            extra = owner_task_view.version(runtime, changes, owner)
        return _screen(visit.request, changes, extra, lambda: owner_task_view.task_view(
            runtime, owner, query["task_id"], query.get("project"), visit.request_id))
    return await in_worker(read)


async def _due_reminders(runtime, context):
    args, options = {"shape": "reminder", "due": True, "limit": 100, "recipient_id": context.principal_id}, InvocationOptions()
    root_scope("schedules_list", args, options)
    return await _invoke(runtime, context, "schedules_list", args, options)


@_page("The start of the dashboard is for the owner", None, "GET root/start")
async def _start(visit):
    """Each part by the handler of its own route. The owner is looked up once, for all of them."""
    from qorqut.management.identity import configured_ordubashy
    api, request, runtime = visit.api, visit.request, visit.runtime
    names, agent = asked(request.query_params.get("parts", "")), request.query_params.get("agent")
    changes = getattr(runtime, "changes", None)
    position = None if changes is None else changes.mark()
    if agent and not UUID_TEXT.fullmatch(agent):
        raise invalid("agent is the id of an agent")

    def owner():
        context = api.require_installation_owner(request, visit.actor, headers="The start of the dashboard is for the owner",
                                                 others="Only the installation owner can open the dashboard")
        if agent or OF_AGENT.isdisjoint(names):
            return context, agent
        with runtime.database.read() as uow:
            return context, configured_ordubashy(uow)
    context, agent = await in_worker(owner)

    async def read(path):
        if path is None:
            return await _due_reminders(runtime, context)
        inner = part_request(request, path)
        part = _Visit(api, inner, _path_parts(inner), visit.actor, visit.request_id)
        part.context, part.of_owner = context, True
        return await api.answer(part)

    async def answer(name):
        path = PARTS[name]
        if name in OF_AGENT:
            if not agent:
                return None, failure(not_found("There is no coordinator agent"), visit.request_id), None
            path = path.format(agent=agent)
        result = await api.answered(read(path), visit.request_id)
        tagged = name in view_stream.KEYS and result.status_code == 200
        return path, result, await view_stream.tag(api.shared_views, name, result) if tagged else None
    return Parts(names, answer, partial(streaming, request), position)


@_page("Reply notifications are for the owner's dashboard", None, "GET root/reply-notifications")
async def _reply_notifications(visit):
    from qorqut.reply_notifications import replies, replies_version
    after = visit.request.query_params.get("communications_after")
    if after is not None:
        if not after.isdigit():
            raise invalid("communications_after must be a non-negative integer")
        after = int(after)

    def read():
        runtime, context, changes = visit.runtime, visit.context, getattr(visit.runtime, "changes", None)
        extra = None if changes is None else {"sources": replies_version(runtime, changes), "owner": context.principal_id}
        return revalidated(visit.request, changes, (), None, lambda: _ok(
            replies(runtime, context, True, after, owner=visit.actor.principal.id), visit.request_id), extra)
    return await in_worker(read)


@_page("Walkthrough preferences are for the owner's dashboard", None, "GET POST root/onboarding")
async def _onboarding(visit):
    from qorqut.onboarding_preferences import progress
    return partial(progress, visit.folder, visit.actor.principal.id, await visit.body(1024))


@_page("The Qorqbot account is for the owner's dashboard", "Only the installation owner can manage the Qorqbot account",
       "GET root/account", "POST root/account/start", "POST root/account/verify", "POST root/account/logout")
async def _account(visit):
    from qorqut import account
    body, action = await visit.body(2048), visit.parts[-1]
    if body is None:
        return partial(account.owner_view, visit.folder)
    if action == "logout":
        return partial(account.logout, visit.folder)
    return partial(account.start if action == "start" else account.verify, visit.folder, body)


@_page("Settings details are for the owner's dashboard", "Only the installation owner can read these settings",
       "GET root/about")
async def _about(visit):
    from qorqut import owner_settings
    return partial(owner_settings.about_view, runtime_directory=visit.folder)


@_page("Scheduled view is for the owner's dashboard", "Only the installation owner can read scheduled items",
       "GET root/scheduled")
async def _scheduled(visit):
    from qorqut.scheduled_view import scheduled_view
    return partial(scheduled_view, visit.runtime)


@_page("Sessions are for the owner's dashboard", "Only the installation owner can read sessions", "GET root/sessions")
async def _sessions(visit):
    from qorqut.sessions.view import sessions_view
    return partial(sessions_view, visit.runtime, visit.request.query_params.get("state", "all"))


@_page("Backup notices are for the owner's dashboard", "Only the installation owner is told about backups",
       "GET POST root/backup-notices")
async def _backup_notices(visit):
    body = await visit.body(1024)
    if body is None:
        return partial(backup_notices.view, visit.runtime)
    checked_fields(body, {"close"}, {"close"})
    if not isinstance(body["close"], str) or not 0 < len(body["close"]) <= 64:
        raise invalid("Name the notice to close")
    return partial(backup_notices.close, visit.runtime, body["close"])


@_page("Updates are for the owner's dashboard", "Only the installation owner can update Qorqbot",
       "GET POST root/app-update")
async def _app_update(visit):
    from qorqut import app_update
    body = await visit.body(1024)
    if body is None:
        return partial(app_update.view, visit.folder)
    checked_fields(body, {"action"}, {"action"})
    if body["action"] not in ("check", "download", "cancel", "restart", "dismiss"):
        raise invalid("Choose a valid update action.")
    return partial(app_update.act, visit.folder, body["action"])


@_page("Agent trust consent is for the owner's dashboard", "Only the installation owner can change agent trust",
       "GET POST root/agent-trust")
async def _agent_trust(visit):
    visit.api.require_terminals()
    from qorqut.agent_trust import owner_view
    return partial(owner_view, visit.runtime, await visit.body(1024), visit.request.query_params.get("agent_id"))


@_page("How agents run is for the owner's dashboard", "Only the installation owner can change how agents run",
       "GET POST root/agents/runtime")
async def _agents_runtime(visit):
    switch, owner = getattr(visit.runtime, "runtime_switch", None), visit.context.principal_id
    if switch is None:
        raise DomainError("operation_unavailable", "Switching how agents run is not available")
    body = await visit.body(1024)
    if body is None:
        return partial(switch.view, owner)
    checked_fields(body, {"mode", "force", "trust"}, {"mode"})
    if body["mode"] not in ("managed", "terminal"):
        raise invalid("Choose managed or terminal")
    flags = {flag: body.get(flag, False) for flag in ("force", "trust")}
    for flag, value in flags.items():
        if type(value) is not bool:
            raise invalid(f"{flag} must be true or false")
    return partial(switch.start, owner, body["mode"], **flags)


@_page("The Context filing setting is for the owner's dashboard", "Only the installation owner can change Context filing",
       "GET POST root/context-filing")
async def _context_filing(visit):
    from qorqut.shared_context import filing_settings
    body = await visit.body(1024)
    if body is None:
        return partial(filing_settings.view, visit.runtime)
    checked_fields(body, {"client", "model"})
    return partial(filing_settings.change, visit.runtime, body)


@_page("Agent clients are for the owner's dashboard", "Only the installation owner can set up agent clients",
       "GET POST root/agent-clients")
async def _agent_clients(visit):
    from qorqut import owner_settings
    body = await visit.body(1024)
    if body is None:
        return owner_settings.agent_clients_view
    checked_fields(body, {"provider", "action", "code", "method"}, {"provider", "action"})
    provider, action = body.pop("provider"), body.pop("action")
    if provider not in ("claude", "codex") or action not in owner_settings.ACTIONS:
        raise invalid("Choose claude or codex, and download, cancel_download, connect, switch, cancel_connect or submit_code")
    for field, limit in (("code", 512), ("method", 20)):
        text = body.get(field, "")
        if not isinstance(text, str) or len(text) > limit:
            raise invalid(f"{field} must be text of at most {limit} characters")
    return partial(owner_settings.agent_clients_action, provider, action, **body)


@_page("Extensions are listed for the owner's dashboard", "Only the installation owner can see the extensions",
       "GET root/connectors")
async def _connectors(visit):
    from qorqut import connectors
    fields = visit.request.query_params.getlist("fields")
    if fields not in ([], ["status"]):
        raise invalid("The only selection of fields is status")
    return partial(connectors.statuses if fields else connectors.view, visit.runtime)


_BROWSER = "Browser setup is for the owner's dashboard", "Only the installation owner can set up the agent browser"


@_page(*_BROWSER, "GET POST root/browser-accounts")
async def _browser_accounts(visit):
    from qorqut.browser import sign_in
    body = await visit.body(2048)
    if body is None:
        return partial(sign_in.accounts, visit.runtime)
    checked_fields(body, {"action", "site"}, {"action", "site"})
    if body["action"] != "sign_out":
        raise invalid("Settings can only sign out. Ask Ordubashy to connect a website.")
    return partial(sign_in.sign_out, visit.runtime, body["site"])


@_page(*_BROWSER, "GET POST root/browser-setup")
async def _browser_setup(visit):
    from qorqut.browser import setup
    body = await visit.body(1024)
    if body not in (None, {"action": "retry"}):
        raise invalid("Browser setup supports retry")
    return partial(setup.ensure_all if body else setup.view, visit.runtime)


@_page("Agent pins are for the owner's dashboard", None, "GET POST root/agent-pins")
async def _agent_pins(visit):
    from qorqut.dashboard_preferences import pins
    return partial(pins, visit.folder, visit.actor.principal.id, await visit.body(65536))


@_page("Testing mode is for the owner's dashboard", None, "GET POST root/testing-mode")
async def _testing_mode(visit):
    from qorqut.dashboard_preferences import testing_mode
    return partial(testing_mode, visit.folder, visit.actor.principal.id, await visit.body(65536))


@_page("The timezone is for the owner's dashboard", None, "GET POST root/operational-timezone")
async def _operational_timezone(visit):
    from qorqut.dashboard_preferences import operational_timezone
    body = await visit.body(65536)
    if body is not None and _installation_owner_id(visit.runtime) != visit.actor.principal.id:
        raise forbidden("Only the installation owner sets the timezone")
    return partial(operational_timezone, visit.folder, body)


@_page("Display choices are for the owner's dashboard", None, "GET root/display-preferences")
async def _display_preferences(visit):
    from qorqut.dashboard_preferences import display
    return partial(display, visit.folder, visit.actor.principal.id)


@_page("Calendar statuses are for the owner's dashboard", None, "GET POST root/calendar-statuses")
async def _calendar_statuses(visit):
    from qorqut.calendar.preferences import statuses
    return partial(statuses, visit.runtime, visit.context, await visit.body(131072))


def _installation_owner_id(runtime):
    with runtime.database.read() as uow:
        installation = uow.repository("installation").get("service")
    return installation["owner_principal_id"] if installation else None


def _require_owner(runtime, context, refusal):
    if context.principal_kind != "human" or _installation_owner_id(runtime) != context.principal_id:
        raise forbidden(refusal)


async def _invoke(runtime, context, operation, *args, statuses=None):
    return response(await in_worker(runtime.application.invoke, context, operation, *args), statuses=statuses)


def _file_viewer(api, actor):
    from qorqut.file_viewer.service import FileViewer

    def scope(project_id):
        if project_id is None:
            return api.context(actor)[0]
        with api.runtime.database.read() as uow:
            row = uow.connection.execute("SELECT slug FROM projects WHERE id=? AND archived_at IS NULL",
                                         (project_id,)).fetchone()
        if row is None:
            raise not_found("Project is not available to this principal")
        return api.context(actor, row["slug"])[0]
    return FileViewer(api.runtime, scope)


async def _browser_pictures(runtime, request, live, agent_id, tab, width):
    def event(name, data):
        return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()

    limiter, listed, checked, sent = anyio.CapacityLimiter(1), None, 0.0, time.monotonic()
    # Opened in the generator and shielded, like the close below: a cancelled request would otherwise leak the view.
    refusal = None
    with anyio.CancelScope(shield=True):
        try:
            view, port = await in_worker(live.open_view, runtime, agent_id, tab, width)
        except DomainError as error:
            refusal = event("refused", {"code": error.code, "message": error.message})
    if refusal is not None:
        yield refusal
        return
    try:
        yield event("open", {"view": view.id, "tab": tab})
        while await streaming(request):
            if time.monotonic() - checked >= 2:
                tabs = await in_worker(live.tabs, port)
                checked = time.monotonic()
                if tabs != listed:
                    listed = tabs
                    yield event("tabs", tabs)
                if all(item["id"] != tab for item in tabs):
                    break
            picture = await anyio.to_thread.run_sync(view.next, 0.5, limiter=limiter)
            if picture is not None:
                yield event("frame", picture)
            elif time.monotonic() - sent >= 15:
                yield b": heartbeat\n\n"
            else:
                continue
            sent = time.monotonic()
        yield event("closed", {})
    except (live.Closed, DomainError):
        yield event("closed", {})
    finally:
        with anyio.CancelScope(shield=True):
            await in_worker(view.close)


SIGNED = {"proposal_revision", "payload_hash", "expected_status_revision", "idempotency_key"}
RESPONSE_FIELDS = {"notes", "selected_choices", "draft_values", "draft_answer", "answers", "talk_first"}
# Media type (None: the viewer found it) and policy of each file a browser shows. The sandbox gives a page of the owner's
# files its own origin, away from the owner API; the browser's PDF viewer does not run in one.
FILE_VIEWS = {
    "image": (None, "default-src 'none'; sandbox"),
    "video": (None, "default-src 'none'; sandbox"),
    "page": ("text/html; charset=utf-8", "sandbox allow-scripts allow-forms allow-popups allow-modals"),
    "pdf": ("application/pdf", "default-src 'none'"),
}


async def _signoff_queue(runtime, request, context):
    args, scope = dict(request.query_params), "project" if context.project_id else "global"
    if "limit" in args:
        try:
            args["limit"] = int(args["limit"])
        except ValueError:
            raise invalid("Signoff limit must be an integer") from None
    if args.get("updated_after") == "0":
        args["updated_after"] = 0
    if "responded" in args:
        if args["responded"] not in ("true", "false"):
            raise invalid("responded must be true or false")
        args["responded"] = args["responded"] == "true"
    args.update({key: args[key].split(",") for key in ("states", "execution_states") if key in args})
    if args.setdefault("scope", scope) != scope:
        raise forbidden("Queue scope differs from the URL")
    return await revalidated_async(request, runtime.changes, {"signoffs"}, context.project_id,
                                   partial(_invoke, runtime, context, "signoffs_list", args))


async def _signoff_detail(api, request, context, signoff_id):
    before, arguments = request.query_params.get("draft_history_before"), {}
    if before is not None:
        if not re.fullmatch("[1-9][0-9]{0,17}", before):
            raise invalid("draft_history_before must be a positive integer")
        arguments["draft_history_before"] = int(before)

    async def produce():
        return response(await in_worker(partial(api.runtime.signoffs.get, context, signoff_id, **arguments)))

    changes = getattr(api.runtime, "changes", None)
    if changes is None or await in_worker(api.shows_live_tab, context, signoff_id):
        return await produce()
    from qorqut.attention_queue import detail_version
    extra = {"sources": detail_version(api.runtime, changes), "owner": context.principal_id}
    return await revalidated_async(request, changes, {"signoffs", "tasks", "agents"}, context.project_id, produce, extra)


async def _authenticate(api, request, method):
    await in_worker(api.runtime.require_authority)
    actor = await in_worker(method, request.headers.get("authorization"))
    request.scope["qorqut.auth"] = actor
    return actor


async def _agent_call(api, request, refusal, required, optional="", *, limit=8192):
    """``(actor, body)`` of a hook; the body names the registration its credential is bound to."""
    actor = await _authenticate(api, request, api.authentication.agent)
    body, required = await read_json(request, limit=limit), ["registration_id", *required.split()]
    checked_fields(body, required + optional.split(), required)
    if body["registration_id"] != actor.registration_id:
        raise forbidden(refusal)
    return actor, body


async def _agent_context(api, actor, **kwargs):
    return await in_worker(partial(api.runtime.agent_context, actor.principal, **kwargs))


async def _focus_browser(api, request):
    actor, body = await _agent_call(api, request, "Browser registration is not bound to this credential",
                                    "consumer_id command command_id phase", "turn_id lease_id")
    # The full agent context would rebuild the startup bundle for every browser command.
    context, _ = await in_worker(api.context, actor)
    access, turn = getattr(api.runtime, "browser_access", None), None
    if access is not None and body["phase"] == "running":
        turn = await in_worker(access.configured_control, actor.principal)
    activity = {key: body[key] for key in ("consumer_id", "command", "command_id", "phase")}
    data = await in_worker(partial(api.runtime.focus.browser_activity, context, **activity))
    return {**data, "browser_turn": turn} if turn else data


async def _readiness(api, request):
    """Checks the prepared registration and changes nothing."""
    actor, body = await _agent_call(api, request, "Readiness registration is not bound to this credential", "")
    config = await in_worker(partial(api.runtime.resolver.resolve_agent_config, actor.principal,
                                     session_registration={"registration_id": body["registration_id"]}))
    return {"ready": config.data.get("preparation", {}).get("ready") is True,
            "effective_config_id": config.effective_config_id}


async def _recovery(api, request):
    """Announces a prepared context handoff to its own native session; acknowledges no inbox event."""
    actor, body = await _agent_call(api, request, "Recovery registration is not bound to this credential",
                                    "consumer_id notification_id runtime", "owner binding_generation")
    episode = body["notification_id"]
    try:
        canonical = str(uuid.UUID(episode)) == episode
    except (ValueError, TypeError, AttributeError):
        canonical = False
    if not canonical:
        raise invalid("Recovery notification requires its episode UUID")
    await _agent_context(api, actor, diagnostic=True)
    nudges = api.runtime.inbox_nudges
    if nudges is None:
        raise DomainError("inbox_delivery_unavailable", "Native input is not running", retryable=True)
    return await in_worker(partial(nudges.recovery_notice, actor.principal.id, episode, consumer_id=body["consumer_id"]))


async def _attention_hook(api, request):
    """Takes a notes report only (``qorqut.notes_hook``); it carries up to twenty paths."""
    actor, body = await _agent_call(api, request, "Attention hook registration does not match credential",
                                    "session_id action project_folder paths", limit=128 * 1024)
    if body["action"] != "notes-written":
        raise invalid("Invalid attention hook action")
    from qorqut import notes_hook
    context = await _agent_context(api, actor)
    return {"result": await in_worker(notes_hook.report, api.runtime, context, body["session_id"], body["project_folder"],
                                      body["paths"])}


async def _checkpoint(api, request):
    actor, body = await _agent_call(api, request, "Checkpoint registration is not bound to this credential",
                                    "session_id turn_id", "allow_correction claim_id binding_generation focus_only")
    body.pop("focus_only", None)  # older installed hooks still send it
    context = await _agent_context(api, actor, diagnostic=True)
    return await in_worker(partial(api.runtime.checkpoints.check, context, **body))


async def _connector_gate(api, request):
    actor, body = await _agent_call(api, request, "Connector approval is not bound to this credential",
                                    "session_id tool_name tool_input", limit=65536)
    from qorqut import connector_gate
    context = await _agent_context(api, actor)
    return await in_worker(connector_gate.check, api.runtime, context, body["tool_name"], body["tool_input"])


async def _deliveries(api, request):
    actor, body = await _agent_call(api, request, "Extension deliveries are not bound to this credential",
                                    "session_id point deliveries", limit=65536)
    await _agent_context(api, actor, diagnostic=True)
    return await in_worker(api._extension_deliveries, actor, body)


async def _delivery_receipt(api, request):
    actor, body = await _agent_call(api, request, "Bootstrap registration is not bound to this credential",
                                    "session_id event effective_config_id bundle_hash emitted_at")
    await _agent_context(api, actor, diagnostic=True)
    return await in_worker(partial(api.runtime.resolver.record_delivery, actor.principal, **body))


async def _bootstrap_check(api, request):
    actor, body = await _agent_call(api, request, "Bootstrap registration is not bound to this credential",
                                    "session_id runtime owner state")
    from qorqut.bootstrap import notice_check
    body["agent_runtime"] = body.pop("runtime")
    return {"unchanged": await in_worker(partial(notice_check.unchanged, api.runtime, actor.principal, **body))}


def _notice_state(runtime, principal, body, value):
    """What the hook keeps to ask later whether a system notice needs a preparation at all; without it, it does."""
    from qorqut.bootstrap import notice_check
    try:
        return notice_check.digest(runtime, principal, registration_id=body["registration_id"],
                                   session_id=body["session_id"], config_id=value["effective_config_id"],
                                   first_conversation=value.get("first_conversation", ""))
    except Exception:
        logger.exception("The preparation digest of %s is unavailable", principal.id)
        return None


async def _bootstrap(api, request):
    actor, body = await _agent_call(api, request, "Bootstrap registration is not bound to this credential",
                                    "session_id event", "last_effective_config_id runtime")
    await _agent_context(api, actor, diagnostic=True)
    runtime, registration, session = api.runtime, body["registration_id"], body["session_id"]
    value = await in_worker(partial(runtime.resolver.bootstrap, actor.principal, **body))
    if not value.get("ready"):
        return value
    if runtime.activity:
        value["activity_available"] = await in_worker(
            runtime.activity.register_session, await _agent_context(api, actor), registration, session,
            body.get("runtime", "claude-code"))
    if value.get("inbox_available"):
        context = await _agent_context(api, actor)
        try:
            value.update(await in_worker(_start_inbox, runtime, context, actor.principal.id, body))
        except DomainError as error:
            if error.code not in ("inbox_binding_required", "inbox_binding_ambiguous", "inbox_session_superseded",
                                  "inbox_generation_stale", "inbox_selection_required"):
                raise
            value.update(inbox_available=False, inbox_binding_error=error.code)
    if "mandatory_context" in value:
        from qorqut.service.environment import bootstrap_environment
        value["environment"] = await in_worker(bootstrap_environment, runtime, await _agent_context(api, actor))
    hooks = await in_worker(api._extension_hook_entries, actor.principal.id)
    if hooks:
        value["extension_hooks"] = hooks
    state = await in_worker(_notice_state, runtime, actor.principal, body, value)
    if state:
        value["state"] = state
    return value


def _start_inbox(runtime, context, agent_id, body):
    from qorqut.bootstrap.native_binding import NativeBindingAdapter
    registration, session = body["registration_id"], body["session_id"]
    with runtime.database.read() as uow:
        owner = uow.connection.execute("SELECT binding_json,generation,consumer_id FROM native_session_owners "
                                       "WHERE agent_id=?", (agent_id,)).fetchone()
    adapter = getattr(runtime, "native_binding_adapter", None) or NativeBindingAdapter(runtime)
    try:
        binding, state = adapter.verify(agent_id, registration, session,
                                        previous=json.loads(owner["binding_json"]) if owner else None)
    except DomainError:
        # The session that owns the inbox keeps its row and binding when its process cannot be verified now.
        if not owner or owner["consumer_id"] != session:
            raise
        binding, state = None, "unknown"
    return runtime.inbox.start_session(context, registration, session, body["event"], binding=binding,
                                       old_state=state, expected_generation=owner["generation"] if owner else 0)


AGENT_HOOKS = {
    "focus/browser": _focus_browser, "readiness": _readiness, "inbox/recovery": _recovery,
    "attention-hook": _attention_hook, "checkpoint": _checkpoint, "connector-gate": _connector_gate,
    "extension-deliveries": _deliveries, "bootstrap": _bootstrap, "bootstrap/check": _bootstrap_check,
    "bootstrap/receipt": _delivery_receipt}


class HTTPAPI:
    terminals = None
    NOT_SET_UP = "This extension is not set up."

    def __init__(self, runtime, authentication, origins, *, compatibility=None, terminals=None):
        self.runtime, self.authentication, self.origins = runtime, authentication, origins
        self.compatibility, self.terminals, self.route_counters = compatibility, terminals, RouteCounters()
        self.shared_views = Shared()  # of the change streams
        selection = runtime.selection
        self.statuses, self.guards = selection.error_statuses, selection.operation_guards()
        owner_routes, self.integration_routes, self.agent_routes = selection.routes()
        self.owner_routes = self.guard_extension_routes(owner_routes)

    def require_installation_owner(self, request, actor, *, headers, others):
        """The owner's context. ``headers`` refuses an Authorization header, ``others`` everybody else."""
        _refuse_bearer(request, headers)
        context, _ = self.context(actor)
        _require_owner(self.runtime, context, others)
        return context

    def guard_extension_routes(self, routes):
        """Wraps the routes of the extensions loaded from a folder: for the owner's dashboard only, and only when ready."""
        registry = getattr(self.runtime, "extension_registry", None)
        loaded = registry.loaded if registry is not None else ()

        def guarded(path, handler):
            ours = path[:2] == ("root", "extensions") and len(path) > 2 and path[2] in loaded
            return self._guarded(path[2], handler) if ours else handler
        return MappingProxyType({key: guarded(key[1], handler) for key, handler in routes.items()})

    def _guarded(self, extension_id, handler):
        def admit(request, actor):
            self.require_installation_owner(request, actor, headers="Extension routes are for the owner's dashboard",
                                            others="Only the installation owner can use extension routes")
            if self.runtime.extension_registry.get(extension_id).status != "ready":
                raise DomainError("operation_unavailable", self.NOT_SET_UP)

        async def route(api, request, actor, request_id):
            await in_worker(admit, request, actor)
            return await handler(api, request, actor, request_id)
        return route

    def require_terminals(self):
        if self.terminals is not None:
            return self.terminals.require_terminals()
        from qorqut.managed_runtime import mode
        if mode.is_terminal(getattr(self.runtime, "paths", None)):
            raise DomainError("operation_unavailable", "Agent terminals are not available on this installation")
        raise DomainError("terminal_mode_off", "Agents run as managed sessions on this installation.")

    def own_project_fields(self, operation):
        return own_project_fields(self.runtime.registry, operation)

    def record_located(self, operation):
        return record_located(self.runtime.registry, operation)

    def context(self, actor, slug=None):
        return owner_context(self.runtime, actor.principal.id, slug)

    def session_data(self, actor):
        principal = actor.principal
        owner = _installation_owner_id(self.runtime) == principal.id
        return {"principal_id": principal.id, "principal_kind": "human", "display_name": principal.display_name,
                "is_owner": owner, "is_installation_owner": owner, "operational_timezone": local_time.current_timezone(),
                "operational_timezone_source": local_time.timezone_source()}

    @staticmethod
    def _transport_operation(parts):
        match parts:
            case ["agent", ("readiness" | "bootstrap" | "browser" | "focus" | "inbox" | "checkpoint" | "connector-gate"
                            | "extension-deliveries") as name, *_]:
                return "agent." + name
            case ["root", "operations", *_]:
                return "root.operation"
            case ["project", _, *tail] if "operations" in tail:
                return "project.operation"
            case ["agent" | "project" | "session" | "me" | "root" as name, *_]:
                return name
        return "request"

    @staticmethod
    def _route_pattern(parts):
        """At most four segments and a "…", with every slug and id templated: no counter row per value ever seen."""
        def segment(index, part):
            if parts[0] == "project" and index == 1:
                return "{slug}"
            # A Task id has no fixed form, so its place tells it.
            task = index == 3 and parts[0] == "project" and parts[2] == "task"
            return "{id}" if task or UUID_TEXT.fullmatch(part) else part
        return "/api/" + "/".join([segment(*item) for item in enumerate(parts[:4])] + ["…"] * (len(parts) > 4))

    async def __call__(self, request):
        result = await self._dispatch(request)
        if isinstance(result, Parts):  # its parts are read while it is sent, so it counts when it ends
            self._figures(request, 0)
            result.finished = partial(self._count, request)
        else:
            self._count(request, len(getattr(result, "body", None) or b""))
        return result

    @staticmethod
    def _figures(request, byte_count):
        """What the request cost until now, also for its Server-Timing header."""
        timing = REQUEST_TIMING.get()
        figures = {"total_ms": 0.0 if timing is None else (time.monotonic() - timing.started) * 1000}
        for name in ("db", "db_wait", "db_read", "db_write", "queue", "resume", "files"):
            figures[name + "_ms"] = getattr(timing, name + "_seconds", 0.0) * 1000
        for name in ("units", "read_units", "write_units"):
            figures[name] = getattr(timing, name, 0)
        figures["response_bytes"] = byte_count
        request.scope.update({"qorqut." + name: figure for name, figure in figures.items()})
        return figures

    def _count(self, request, byte_count):
        figures = self._figures(request, byte_count)
        self.route_counters.record(
            request.method, self._route_pattern(_path_parts(request)), total_ms=figures["total_ms"], db_ms=figures["db_ms"],
            units=figures["units"], byte_count=byte_count, etag=request.scope.get("qorqut.etag"))

    async def _dispatch(self, request):
        request_id, parts = new_id(), _path_parts(request)
        request.scope["qorqut.request_id"] = request_id
        request.scope["qorqut.transport_operation"] = self._transport_operation(parts)
        # Never reset: each request is a task with a context of its own.
        timing = RequestTiming()
        REQUEST_TIMING.set(timing)
        WALKED.set(partial(timing.add, "files_seconds"))
        PAUSE.set(partial(backup_notices.refusal, self.runtime))
        return await self.answered(self._routed(request, parts, request_id), request_id)

    async def _routed(self, request, parts, request_id):
        self.origins.validate(request)
        if "token" in request.query_params:
            raise DomainError("invalid_request", "Query credentials are accepted only by the dashboard bootstrap page")
        if parts[0] == "agent":
            return await self.agent_route(request, parts)
        if parts[0] == "integrations":
            return await self.integration_route(request, parts)
        return await self._owner_route(request, parts, request_id)

    async def answered(self, answer, request_id):
        """The response of ``answer``, or the one that says why there is none."""
        try:
            return await answer
        except DomainError as error:
            return failure(error, request_id, statuses=self.statuses)
        except Exception as error:
            logger.exception("HTTP request failed: %s", request_id)
            return failure(error, request_id)

    async def _owner_route(self, request, parts, request_id):
        """Without a credential of its own the dashboard acts as the installation owner."""
        authorization = request.headers.get("authorization")
        kind = getattr(self.authentication, "credential_kind", None)
        if authorization and kind is not None and await in_worker(kind, authorization) == "integration":
            raise forbidden("Integration credentials are accepted only on the integration routes")
        actor = await in_worker(lambda: AuthenticatedPrincipal(self.authentication.installation_owner()[0]))
        method, path = request.method, "/".join(parts)
        if method not in ("GET", "HEAD"):
            self.origins.validate(request, mutation=True)
        # Why changes are paused stays readable also when the saved gate is the reason.
        if not (path == "session" and method in ("GET", "POST")
                or (method, path) == ("GET", "root/backup-notices") and backup_notices.readable(self.runtime)):
            await in_worker(self.runtime.require_authority)
        return await self.answer(_Visit(self, request, parts, actor, request_id))

    async def answer(self, visit):
        """For the installation owner, once the installation may be used."""
        request, method, path = visit.request, visit.request.method, "/".join(visit.parts)
        if path == "session" and method in ("GET", "POST"):
            return _ok(self.session_data(visit.actor), visit.request_id)
        if (method, path) == ("GET", "root/extensions"):
            return _ok(self.runtime.selection.shell_assets(), visit.request_id)
        extension = self.owner_routes.get((method, tuple(visit.parts)))
        if extension is not None:
            return await extension(self, request, visit.actor, visit.request_id)
        if (method, path) in _PAGES:
            return await self._open_page(visit, *_PAGES[method, path])
        return await self._route(visit)

    async def _open_page(self, visit, bearer, others, handler):
        if others is None or visit.of_owner:
            _refuse_bearer(visit.request, bearer)
        else:
            visit.context = await in_worker(partial(
                self.require_installation_owner, visit.request, visit.actor, headers=bearer, others=others))
        found = await handler(visit)
        return _private(found if isinstance(found, Response) else await visit.answer(found))

    async def _route(self, visit):
        request, runtime, parts, request_id = visit.request, self.runtime, visit.parts, visit.request_id
        from qorqut.agentic import browse_http
        if browse_http.matches(parts):
            context = self.require_installation_owner(
                request, visit.actor, headers="Agentic layer requires the owner dashboard identity",
                others="Agentic layer is for the installation owner")
            return await browse_http.route(runtime, request, context, parts, request_id)
        from qorqut.overseer import http as overseer
        if overseer.matches(parts):
            _refuse_bearer(request, "Overseer reads require the owner dashboard identity")
            return await overseer.route(runtime, request, visit.context, parts, request_id)
        from qorqut.native_chat import http as native_chat
        if native_chat.matches(parts) and runtime.native_chat is not None:
            return await native_chat.route(runtime, request, visit.actor.principal.id, parts, request_id)
        match [request.method, *parts]:
            case (["GET", "root", "connections", extension_id] | ["GET", "root", "connections", extension_id, "image"]
                  | ["POST", "root", "connections", extension_id]):
                return await self._connection(visit, extension_id)
            case ["GET", "root", "agents"]:
                return await _invoke(self.runtime, visit.context, "agents_list", {})
            case ["GET" | "POST", "root", "agents", agent_id, "focus-layout"]:
                return await self.focus_layout(request, visit.context, agent_id, request_id)
            case ["GET", "root", "agents", agent_id, "browser-surfaces"] if self.compatibility:
                surfaces = await in_worker(self.compatibility.local_files.browser_surfaces, visit.context, agent_id)
                return JSONResponse(surfaces, headers=NO_STORE)
            case [_, "root", "agents", agent_id, "browser-live", *tail]:
                return await self.browser_live(request, visit.context, agent_id, tail, request_id)
            case [_, "root", "terminal" | "terminals" | "workspace-terminal", *_] if self.terminals:
                return await self.terminals.route(request, visit.context, None, parts[1:])
            case [_, "root", "agents" | "terminal" | "terminals" | "workspace-terminal", *_]:
                raise not_found("Global agent endpoint is not registered")
            case [_, "root", "release", step]:
                return await self._release(request, step)
            case ["GET", "root", "perf"]:
                return _ok({"routes": self.route_counters.snapshot()}, request_id)
            case [_, "root", "files", *tail]:
                return await self.files_route(request, visit.actor, tail)
            case [_, "root", "expert-agents", *tail]:
                return await self.expert_agents_route(request, tail, request_id)
            case [_, "root", "oncall", *tail] if getattr(runtime, "oncall", None) is not None:
                return await runtime.oncall.route(request, tail, request_id)
            case ["GET", "root", "events"]:
                same_origin(request, "The change feed stream must originate in this dashboard")
                return self._events_stream(request)
            case ["GET", "root", "projects", "archived"]:
                return await _invoke(self.runtime, visit.context, "project_archived_list", {})
            case ["POST", "root", "project-restore"]:
                context = visit.context
                args, options = split_options(await read_json(request), domain_fields=("project_id",))
                if _names_project(options):
                    raise forbidden("This endpoint requires Global scope")
                return response(await in_worker(runtime.domains.archive.restore, context, args, options))
            case (["POST", "root", "operations", "tasks_outcome_decide"]
                  | ["POST", "project", _, "operations", "tasks_outcome_decide"]):
                return await self._decide_outcome(visit)
            case ["POST", "root", "operations", operation] if operation == "preferences_list" or any(
                    operation in routes for routes in (ROOT_OPERATION_ROUTES, GLOBAL_MESSAGE_ROUTES, GLOBAL_TABLE_ROUTES)):
                return await self._root_operation(visit, operation)
            case [_, "root", "signoffs", *_]:
                return await self.signoff_route(request, visit.context, parts[1:])
            case [_, "me", "agents" | "attention" | "management", *_]:
                result = await self._me_route(visit)
                if result is not None:
                    return result
            case [_, "project", slug, *tail]:
                return await self._project_route(visit, slug, tail)
        if self.compatibility:
            return await self.compatibility.global_route(request, visit.context, parts)
        raise not_found("Endpoint is not registered")

    async def _connection(self, visit, extension_id):
        context = self.require_installation_owner(
            visit.request, visit.actor, headers="Extensions are set up on the owner's dashboard",
            others="Only the installation owner can set up extensions")
        runtime = self.runtime
        if runtime.extension_registry is None or not runtime.extension_registry.in_use():
            raise not_found("No extension is installed.")
        from qorqut import extension_connections
        if len(visit.parts) == 4:
            image = await in_worker(runtime.extension_setups.image, extension_id)
            headers = {**NO_STORE, "X-Content-Type-Options": "nosniff"}
            return (Response(status_code=404, headers=headers) if image is None
                    else Response(image, media_type="image/png", headers=headers))
        body = await visit.body(65536)
        if body is None:
            return _private(await visit.answer(extension_connections.current, runtime, extension_id))
        asked = extension_connections.parse_action(body)
        # Only a sign-in sends the browser back here.
        signs_in = asked["action"] in ("sign_in", "sign_in_finish")
        origin = self.origins.request_origin(visit.request) if signs_in else None
        done = await in_worker(partial(extension_connections.act, runtime, context, extension_id, asked, origin=origin))
        return response(done) if isinstance(done, OperationResult) else _private(_ok(done, visit.request_id))

    async def _release(self, request, step):
        _refuse_bearer(request, "Release control requires the installation owner dashboard identity")
        from qorqut.release_worker.continuity import snapshot
        if (request.method, step) == ("GET", "status"):
            return _ok(await in_worker(snapshot, self.runtime))
        if request.method != "POST" or step not in ("drain", "resume"):
            raise not_found("Endpoint is not registered")
        body = await read_json(request, limit=8192)
        checked_fields(body, {"timeout"}, {"timeout"})
        if type(body["timeout"]) not in (int, float) or not 0 < body["timeout"] <= 5:
            raise invalid("Drain budget must be at most five seconds")
        admission = self.runtime.application.writer_admission
        if admission is None:
            raise DomainError("operation_unavailable", "Application writer admission is unavailable")
        if step == "resume":
            admission.open()
        else:
            try:
                await in_worker(partial(admission.close_and_wait, timeout=body["timeout"]))
            except TimeoutError:
                admission.open()
                raise DomainError("busy", "Application writers did not drain", retryable=True)
        return _ok({"drained": step == "drain"})

    async def _root_operation(self, visit, operation):
        preferences = operation == "preferences_list"
        context = self.require_installation_owner(
            visit.request, visit.actor, headers="Preferences are for the owner's dashboard",
            others="Only the installation owner can list preferences") if preferences else visit.context
        served = operation in ROOT_OPERATION_ROUTES
        fields = root_domain_fields(self.runtime.registry, operation) if served else ()
        args, options = split_options(await read_json(visit.request), domain_fields=fields)
        if preferences:
            if _names_project(options) or args.get("scope", "global") != "global":
                raise forbidden("This endpoint requires Global scope")
        else:
            root_scope(operation, args, options,
                       located=operation in GLOBAL_TABLE_ROUTES and self.record_located(operation))
        return await _invoke(self.runtime, context, operation, args, options)

    async def _decide_outcome(self, visit):
        """A person's own decision, so no bearer may take it, on the project route neither."""
        context = self.require_installation_owner(
            visit.request, visit.actor, headers="Outcome decisions are for the owner's dashboard",
            others="Only the installation owner can decide an outcome")
        root = visit.parts[0] == "root"
        if not root:
            context, _ = self.context(visit.actor, visit.parts[1])
        args, options = split_options(await read_json(visit.request, limit=8192))
        outcome_scope(args, options, "global" if root else "project")
        return await _invoke(self.runtime, context, "tasks_outcome_decide", args, options, statuses=self.statuses)

    async def _me_route(self, visit):
        """None for a path it does not know."""
        request, runtime, context, answer = visit.request, self.runtime, visit.context, visit.answer
        match [request.method, *visit.parts[1:]]:
            case ["GET", "agents", "activity"]:
                from .compatibility import integer_parameter
                args = dict(request.query_params)
                checked_fields(args, {"limit", "cursor", "agent_id"})
                args.update(limit=integer_parameter(args.get("limit", "100"), "limit", 1, 200), scope="global")
                return await _invoke(self.runtime, context, "agents_activity_list", args)
            case ["GET", "agents", "presence"]:
                return await answer(runtime.activity.presence, context)
            case ["GET", "agents", agent_id, "focus" | "inbox" as shelf, "documents", document_id]:
                return await answer(getattr(runtime, shelf).owner_document, context, agent_id, document_id)
            case ["GET", "agents", agent_id, "focus"]:
                return await answer(runtime.focus.owner_snapshot, context, agent_id)
            case ["POST", "agents", agent_id, "focus", "done"]:
                body = await read_json(request, limit=32768)
                checked_fields(body, {"request_id", "note"}, {"request_id"})
                return await answer(runtime.focus.owner_done, context, agent_id, **body)
            case [_, "agents", _, "focus"] | [_, "agents", _, "focus", _]:
                raise not_found("Focus endpoint is not registered")
            case ["GET", "agents", agent_id, "inbox"]:
                try:
                    after = int(request.query_params.get("after", "0"))
                except ValueError:
                    after = -1
                if after < 0:
                    raise invalid("Inbox cursor must be a nonnegative integer")
                return await answer(runtime.inbox.owner_snapshot, context, agent_id, after=after)
            case ["GET", "attention"] | ["GET", "attention", "deliveries"]:
                from qorqut.service.changes import ANY_SCOPE
                notifications = runtime.signoffs.notifications
                method = notifications.deliveries if len(visit.parts) == 3 else notifications.overview
                all_items = request.query_params.get("all_items", "false").lower() == "true"
                return await revalidated_async(request, runtime.changes, {"tasks", "signoffs", "agents"}, ANY_SCOPE,
                                               partial(answer, method, context, all_items=all_items))
            case ["POST", "attention", "deliveries", delivery_id, "dismiss"]:
                checked_fields(await read_json(request), ())
                return await answer(runtime.signoffs.notifications.dismiss, context, delivery_id)
            case ["POST", "attention", "signoffs", signoff_id, "snooze"]:
                body = await read_json(request)
                checked_fields(body, {"until"}, {"until"})
                return await answer(runtime.signoffs.notifications.snooze, context, signoff_id, body["until"])
            case [_, "attention", *_]:
                raise not_found("Attention endpoint is not registered")
            case ["GET", "management"]:
                return await _invoke(self.runtime, context, "management_list", {"scope": "global", "all_items": True})
            case ["GET", "management", routing_id]:
                return await _invoke(self.runtime, context, "management_get", {"scope": "global", "routing_id": routing_id})
            case ["GET", "management", *_]:
                raise not_found("Management endpoint is not registered")

    async def _project_route(self, visit, slug, tail):
        request = visit.request
        context, project = await in_worker(self.context, visit.actor, slug)
        match [request.method, *tail]:
            case ["GET", "data-uploads", identity, "download"]:
                return await self.data_upload_download(context, identity)
            case [_, "signoffs", *_]:
                return await self.signoff_route(request, context, tail)
            case ["POST", "agents", agent_id, "permissions"]:
                body, fields = await read_json(request), {"expected_revision", "idempotency_key", "overrides"}
                checked_fields(body, fields, fields)
                args = {"agent_id": agent_id, "overrides": body.pop("overrides")}
                return await _invoke(self.runtime, context, "permissions_set", args, InvocationOptions(**body))
            case ["POST", "operations", operation]:
                limit = 28 * 1024 * 1024 if operation == "data_uploads_upload" else JSON_LIMIT
                args, options = split_options(await read_json(request, limit=limit),
                                              domain_fields=self.own_project_fields(operation))
                for guard in self.guards:
                    if guard.names(operation):
                        options = guard.check(request, operation, args, options)
                project_scope(operation, args, options, context)
                return await _invoke(self.runtime, context, operation, args, options, statuses=self.statuses)
            case [_, "chat", *_]:
                raise DomainError("legacy_chat_retired", "Project chat execution is retired; use Chat")
        if self.compatibility:
            return await self.compatibility.project_route(request, context, project, tail)
        raise not_found("Endpoint is not registered")

    async def expert_agents_route(self, request, tail, request_id):
        _refuse_bearer(request, "Expert agents are for the owner's dashboard")
        surface = getattr(self.runtime, "expert_agents", None)
        if surface is None:
            raise not_found("Expert agents are not available on this installation")
        return await surface.route(request, tail, request_id)

    async def files_route(self, request, actor, tail):
        """Every answer is ``private, no-store``; a download is never served as a page of this origin."""
        _refuse_bearer(request, "The file viewer is for the owner's dashboard and takes no bearer credential")
        if request.method == "POST":
            return await self.files_save(request, actor, tail)
        action = tail[0] if request.method == "GET" and len(tail) == 1 else None
        described = action in ("directory", "search", "metadata", "content", "history")
        if not described and action != "download" and action not in FILE_VIEWS:
            raise not_found("File endpoint is not registered")
        from qorqut.file_viewer import service
        from qorqut.file_viewer.paths import reject_bad_escapes
        reject_bad_escapes(request.scope.get("query_string", b""))
        items = request.query_params.multi_items()

        def read():
            viewer = _file_viewer(self, actor)
            if action in ("directory", "search"):
                from qorqut.file_viewer import explorer
                return getattr(explorer, action)(viewer, items)
            if action == "history":
                return viewer.history(*service.parse_history_query(items, viewer.roots))
            return getattr(viewer, action)(viewer.selector(items))

        found = await in_worker(read)
        if described:
            return _private(_ok(found, request.scope["qorqut.request_id"]))
        name, size, body = found
        media_type, policy = FILE_VIEWS.get(action, ("application/octet-stream", None))
        media_type = media_type or name
        headers = {"Cache-Control": "private, no-store", "Content-Length": str(size), "Content-Disposition": "inline"}
        if action in ("download", "pdf"):
            disposition = service.content_disposition(name)
            headers["Content-Disposition"] = (disposition.replace("attachment", "inline", 1) if action == "pdf"
                                              else disposition)
        if policy:
            headers["Content-Security-Policy"] = policy
        if action == "video":
            headers["Accept-Ranges"] = "bytes"
        if isinstance(body, bytes):
            return Response(body, media_type=media_type, headers=headers)
        chunks, status, span = body.chunks, 200, None
        if action == "video":
            span = _byte_range(request.headers.get("range"), size)
        if span == ():
            body.close()
            headers.update({"Content-Range": f"bytes */{size}", "Content-Length": "0"})
            return Response(status_code=416, headers=headers)
        if span:
            start, end = span
            length = end - start + 1
            headers.update({"Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(length)})
            chunks, status = partial(body.chunks_range, start, length), 206
        return StreamingResponse(chunks(), status_code=status, media_type=media_type, headers=headers,
                                 background=BackgroundTask(body.close))

    async def files_save(self, request, actor, tail):
        """``FileViewer.save`` decides what may be edited; the caller has refused every bearer."""
        if tail != ["save"]:
            raise not_found("File endpoint is not registered")
        from qorqut.file_viewer.service import SAVE_REQUEST_BYTES
        body = await read_json(request, limit=SAVE_REQUEST_BYTES)
        checked_fields(body, {"path", "text", "expected_sha256", "edits"}, {"path", "expected_sha256"})

        def save():
            viewer = _file_viewer(self, actor)
            target = viewer.selector([("path", body["path"])])
            return viewer.save(target, body.get("text"), body["expected_sha256"], edits=body.get("edits"))
        return _private(_ok(await in_worker(save), request.scope["qorqut.request_id"]))

    def _events_stream(self, request):
        from qorqut.service.changes import HEARTBEAT_SECONDS
        changes = self.runtime.changes
        if changes is None:
            raise not_found("The change feed is not registered")
        wake = Wake(asyncio.get_running_loop())
        wanted = view_stream.asked(request.query_params.get("views", ""), request.query_params.get("tags", ""))
        subscriber = changes.subscribe(wake.set)

        def frame(event):
            return f"id: {event['seq']}\ndata: {json.dumps(event)}\n\n".encode()

        def reset():
            """The page reads everything again, and what comes after this position is new to it."""
            return f"event: reset\ndata: {json.dumps(changes.mark(), separators=(',', ':'))}\n\n".encode()

        async def events():
            last, beat, views = 0, time.monotonic(), None
            try:
                nonce, since = map(request.query_params.get, ("nonce", "since"))
                resumed = request.headers.get("last-event-id", since)
                if resumed is not None:
                    try:
                        missed = changes.replay_since(int(resumed)) if nonce is since is None else changes.resume(nonce, int(resumed))
                    except ValueError:
                        missed = None
                    if missed is None:
                        yield reset()
                    for event in missed or ():
                        yield frame(event)
                        last = event["seq"]
                views = view_stream.Views(wanted, self.shared_views, partial(self._look, request), wake.set)
                while await streaming(request):
                    wake.clear()
                    try:
                        event = subscriber.queue.get_nowait()
                    except queue.Empty:
                        event = None
                    if subscriber.dropped:
                        subscriber.dropped = False
                        views.changed("*")
                        yield reset()
                    if event is not None:
                        views.changed(event["kinds"])
                        if event["seq"] > last:
                            last = event["seq"]
                            yield frame(event)
                            beat = time.monotonic()
                        continue
                    for message in views.ready():
                        yield message
                        beat = time.monotonic()
                    if time.monotonic() - beat >= HEARTBEAT_SECONDS:
                        yield b": heartbeat\n\n"
                        beat = time.monotonic()
                    with anyio.move_on_after(1):
                        await wake.wait()
            finally:
                changes.unsubscribe(subscriber)
                if views is not None:
                    views.close()
        return event_stream(events(), request)

    async def _look(self, request, name, etag):
        """A view of the change stream, as its own request with this ETag is answered now."""
        asked_again = part_request(request, PARTS[name] or "/root/" + name, etag)
        if PARTS[name] is not None:
            return await self._dispatch(asked_again)

        def owner():
            self.runtime.require_authority()
            return self.require_installation_owner(
                asked_again, AuthenticatedPrincipal(self.authentication.installation_owner()[0]),
                headers="The due reminders are for the owner's dashboard", others="Only the installation owner can read the due reminders")

        async def due():
            context = await in_worker(owner)
            return await revalidated_async(asked_again, self.runtime.changes, view_stream.KINDS[name], None,
                                           partial(_due_reminders, self.runtime, context), {"owner": context.principal_id})
        return await self.answered(due(), new_id())

    async def browser_live(self, request, context, agent_id, tail, request_id):
        from qorqut.browser import live
        _refuse_bearer(request, "The live browser view is for the owner's dashboard")
        _require_owner(self.runtime, context, "Only the installation owner can watch an agent's browser")
        same_origin(request, "The live browser view must originate in this dashboard")
        match [request.method, *tail]:
            case ["GET"]:
                def listing():
                    return {"agent_id": agent_id, "tabs": live.tabs(live.port(self.runtime, agent_id))}
                return _private(_ok(await in_worker(listing), request_id))
            case ["POST", "input"]:
                body = await read_json(request, limit=262144)
                checked_fields(body, {"view", "events", "order"}, {"view", "events"})
                await in_worker(live.view(agent_id, body["view"]).send, body["events"], body.get("order"))
                return _ok({}, request_id)
            case ["POST", "received"]:
                body = await read_json(request, limit=4096)
                checked_fields(body, {"view", "picture", "width"}, {"view", "picture"})
                view = live.view(agent_id, body["view"])
                if body.get("width") is None:
                    view.confirm(body["picture"])  # only notes a number, many times a second: not worth a thread
                else:
                    await in_worker(view.confirm, body["picture"], body["width"])
                return _ok({}, request_id)
            case ["GET", "stream"]:
                query = request.query_params
                return event_stream(_browser_pictures(self.runtime, request, live, agent_id, query.get("tab"),
                                                      query.get("width")))
        raise not_found("Live browser endpoint is not registered")

    async def data_upload_download(self, context, identity):
        def read():
            with self.runtime.database.read() as uow:
                self.runtime.application.authorize(context, self.runtime.registry.get("data_uploads_get"), (), uow)
                return self.runtime.domains.data_uploads.download(context, identity, uow)
        name, data = await in_worker(read)
        return Response(data, media_type="application/octet-stream", headers={
            **NO_STORE, "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe="")})

    def shows_live_tab(self, context, signoff_id):
        """No tag can vouch for a live tab. Also true for an unreadable id, so that the plain read refuses it."""
        try:
            with self.runtime.database.read() as uow:
                return self.runtime.signoffs.notifications.shows_live_tab(context, signoff_id, uow)
        except DomainError:
            return True

    async def signoff_route(self, request, context, tail):
        match [request.method, *tail[1:]]:
            case ["GET"]:
                return await _signoff_queue(self.runtime, request, context)
            case ["GET", signoff_id]:
                return await _signoff_detail(self, request, context, signoff_id)
            case ["POST", signoff_id, "send-now" | "cancel-send" as action]:
                checked_fields(await read_json(request), ())
                call = partial(self.runtime.signoffs.change_held, cancel=action == "cancel-send")
            case ["POST", signoff_id, "draft" | "amend" | "respond" | "approve" | "reject" | "retry" as action]:
                body = await read_json(request, limit=256 * 1024 if action == "draft" else JSON_LIMIT)
                required = SIGNED | {"draft": {"values"}, "amend": {"changes"}}.get(action, set())
                optional = {"draft": (), "amend": (), "respond": RESPONSE_FIELDS}.get(action, {"feedback"})
                checked_fields(body, required.union(optional), required)
                if action == "retry":
                    checked_fields(body, required)
                if action in ("approve", "reject"):
                    body["decision"] = action
                method = {"draft": "save_draft", "approve": "review", "reject": "review"}.get(action, action)
                call = partial(getattr(self.runtime.signoffs, method), **body)
            case _:
                raise not_found("Signoff endpoint is not registered")
        return response(await in_worker(call, context, signoff_id))

    async def integration_route(self, request, parts):
        if not self.integration_routes:
            raise not_found("Endpoint is not registered")
        actor = await _authenticate(self, request, self.authentication.integration)
        if parts[1:2] != [actor.integration_slug]:
            raise forbidden("The integration credential does not own this route")
        route = self.integration_routes.get((parts[1], request.method, tuple(parts[2:])))
        if route is None:
            raise not_found("Integration endpoint is not registered")
        return await route(self, request, actor, request.scope.get("qorqut.request_id", new_id()))

    async def focus_layout(self, request, context, agent_id, request_id):
        _refuse_bearer(request, "Focus layouts are for the owner's dashboard and take no bearer credential")
        from qorqut.focus_layout_preferences import MAX_REQUEST_BYTES, layout, query_flags
        flags, body = query_flags(request.query_params.multi_items()), None
        if request.method == "POST":
            try:
                body = await read_json(request, limit=MAX_REQUEST_BYTES)
            except DomainError as error:
                if error.code != "payload_too_large":
                    raise
                raise invalid("A Focus layout request is limited to 1 MiB",
                               field_errors={"blocks": "the encoded request exceeds 1 MiB"}) from None
        saved = await in_worker(partial(layout, self.runtime, context, agent_id, body, **flags))
        return _private(_ok(saved, request_id))

    async def agent_route(self, request, parts):
        path = tuple(parts)
        extension = self.agent_routes.get((request.method, path)) or self.agent_routes.get((None, path))
        if extension is not None:
            await in_worker(self.runtime.require_authority)
            return await extension(self, request)
        hook = AGENT_HOOKS.get("/".join(parts[1:])) if request.method == "POST" else None
        if hook is None:
            raise not_found("Agent endpoint is not registered")
        return _ok(await hook(self, request))

    def _extension_hook_entries(self, agent_id):
        """By point; a point without an entry is absent."""
        from qorqut import extension_hooks
        entries = extension_hooks.entries_for(getattr(self.runtime, "extension_registry", None), agent_id)
        points = {point: [entry for entry in entries if entry.at == point] for point in ("start", "owner_message")}
        return {point: extension_hooks.hook_entries(chosen) for point, chosen in points.items() if chosen}

    def _extension_deliveries(self, actor, body):
        """Records the items that are, with this digest, an entry in effect for the agent at that point now."""
        from qorqut import extension_hooks
        from qorqut_operations.contracts import utc_now
        point, items, session, agent_id = body["point"], body["deliveries"], body["session_id"], actor.principal.id
        if (point not in ("start", "owner_message") or not isinstance(items, list) or not items
                or not isinstance(session, str) or not 1 <= len(session) <= 200):
            raise invalid("Extension deliveries need a start point, a session and a list of deliveries")
        named = set()
        for item in items:
            if (not isinstance(item, dict) or item.keys() != {"extension_id", "entry_id", "place", "text_sha256"}
                    or not all(isinstance(value, str) for value in item.values())
                    or item["place"] not in ("shown", "rest_file")):
                raise invalid("Invalid extension delivery")
            entry = item["extension_id"], item["entry_id"]
            if entry in named:
                raise invalid("An entry is named twice in one call")
            named.add(entry)
        registry = getattr(self.runtime, "extension_registry", None)
        current = {(entry.extension_id, entry.entry_id): extension_hooks.text_digest(entry.text)
                   for entry in extension_hooks.entries_for(registry, agent_id, point)}
        accepted = [item for item in items if current.get((item["extension_id"], item["entry_id"])) == item["text_sha256"]]
        if accepted:
            with self.runtime.database.transaction(operation="agent.extension_deliveries") as uow:
                self.runtime.application.ensure_writes_open(uow)
                extension_hooks.record(uow.connection, agent_id, point, accepted, at=utc_now(), session_id=session)
        return {"recorded": len(accepted)}
